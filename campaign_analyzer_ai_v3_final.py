"""
AI campaign analyzer
- Extract campaigns/amounts from OCR text
- Draw overlay boxes by OCR coordinate matching
"""

import json
import os
import re
import sys
import builtins
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image
from runtime_utils import configure_windows_stdio, load_api_key

configure_windows_stdio()


_ORIGINAL_PRINT = builtins.print


def _text_quality_score(text: str) -> int:
    """Higher is better for readable mixed Korean/English logs."""
    hangul = sum(1 for ch in text if "가" <= ch <= "힣")
    ascii_readable = sum(1 for ch in text if 32 <= ord(ch) <= 126)
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    replacement = text.count("\ufffd")
    return (hangul * 4) + ascii_readable - (cjk * 4) - (replacement * 2)


def _try_redecode(text: str, src_enc: str, dst_enc: str) -> Optional[str]:
    try:
        # Use replace mode to salvage partially damaged strings.
        return text.encode(src_enc, errors="replace").decode(dst_enc, errors="replace")
    except (LookupError, UnicodeError):
        return None


def _repair_mojibake_text(text: str) -> str:
    """
    Repair common mojibake patterns at print time.
    This keeps runtime behavior unchanged and only improves readability.
    """
    if not text:
        return text
    if all(ord(ch) < 128 for ch in text):
        return text

    candidates = [text]
    for src, dst in (("cp949", "utf-8"), ("euc-kr", "utf-8"), ("latin1", "utf-8")):
        fixed = _try_redecode(text, src, dst)
        if fixed:
            candidates.append(fixed)

    best = max(candidates, key=_text_quality_score)
    original_score = _text_quality_score(text)
    best_score = _text_quality_score(best)

    if best_score >= original_score + 3 and len(best) >= max(1, int(len(text) * 0.7)):
        cleaned = best.replace("?", "")
        cleaned = cleaned.replace("\ufffd", "")
        cleaned = re.sub(r"\?{2,}", " ", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        return cleaned or best
    return text


def print(*args, **kwargs):  # type: ignore[override]
    fixed_args = tuple(_repair_mojibake_text(a) if isinstance(a, str) else a for a in args)
    _ORIGINAL_PRINT(*fixed_args, **kwargs)


# cleaned comment
try:
    from google import genai
    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False


class ImprovedAICampaignAnalyzer:
    """Improved AI-based campaign analyzer."""
    
    def __init__(self, api_key: str = None):
        """Initialize Gemini client with explicit or environment API key."""
        if not GEMINI_AVAILABLE:
            raise ImportError("google-genai package is required. pip install google-genai")

        # API key priority: argument > GEMINI_API_KEY > GOOGLE_API_KEY
        self.api_key = (
            api_key or
            os.environ.get('GEMINI_API_KEY') or
            os.environ.get('GOOGLE_API_KEY')
        )

        if not self.api_key:
            raise ValueError(
                "API 키가 필요합니다.\n"
                "PowerShell에서 실행:\n"
                '  $env:GEMINI_API_KEY = "your-api-key"; python campaign_analyzer_ai_v3_final.py\n'
                "또는 환경변수 GEMINI_API_KEY를 설정하세요."
            )

        self.client = genai.Client(api_key=self.api_key)
        self.model_name = "gemini-2.5-flash"
        print(f"[OK] Gemini client initialized (model={self.model_name})")

    def analyze_campaigns_with_ai(self, ocr_text: str) -> List[Dict]:
        """Extract campaign items from OCR text using Gemini."""
        print(f"[AI] OCR text length: {len(ocr_text)}")

        for attempt in range(2):
            try:
                prompt = self._build_prompt(ocr_text)
                response = self.client.models.generate_content(
                    model=self.model_name,
                    contents=prompt
                )
                result_text = (response.text or "").strip()
                campaigns = self._parse_ai_response(result_text)

                if not campaigns:
                    if attempt == 0:
                        print("[WARN] No campaigns found from AI. Retrying...")
                        continue
                    print("[ERROR] Retry exhausted: no campaigns found.")
                    return []

                validated_campaigns = [
                    camp for camp in campaigns if self._validate_campaign(camp, ocr_text)
                ]
                print(f"[AI] Valid campaigns: {len(validated_campaigns)}")
                return validated_campaigns

            except Exception as e:
                if attempt == 0:
                    print(f"[WARN] AI call failed on attempt {attempt + 1}: {e}. Retrying...")
                    continue
                print(f"[ERROR] Gemini AI error: {e}")
                return []

        return []

    def detect_cost_column_with_ai(self, text_data: List[Dict], image_width: int) -> Optional[Dict]:
        """Detect cost column x-range from OCR tokens using AI + schema-like JSON parsing."""
        if not text_data:
            return None

        # Keep prompt small: only top area tokens where headers usually exist.
        header_candidates = sorted(text_data, key=lambda x: (x.get('top', 0), x.get('left', 0)))[:160]
        compact_tokens = [
            {
                "text": str(item.get("text", ""))[:60],
                "left": int(item.get("left", 0)),
                "top": int(item.get("top", 0)),
                "width": int(item.get("width", 0)),
                "height": int(item.get("height", 0)),
            }
            for item in header_candidates
            if str(item.get("text", "")).strip()
        ]
        if not compact_tokens:
            return None

        prompt = (
            "You are given OCR tokens from an ad-report table image.\n"
            "Find the header that means ad spend/cost (examples: cost, spend, final cost, 광고비, 비용, 최종비용).\n"
            "Return ONLY JSON object with keys:\n"
            '{"header_text":"...", "x_left":123, "x_right":456, "confidence":0.0}\n'
            "If uncertain, return null.\n"
            f"image_width={image_width}\n"
            f"tokens={json.dumps(compact_tokens, ensure_ascii=False)}"
        )
        try:
            response = self.client.models.generate_content(model=self.model_name, contents=prompt)
            text = (response.text or "").strip()
            if not text or text.lower() == "null":
                return None

            # Strip markdown fence if present.
            if text.startswith("```"):
                lines = text.splitlines()
                text = "\n".join(lines[1:-1]).strip()

            data = json.loads(text)
            if not isinstance(data, dict):
                return None

            x_left = int(data.get("x_left", 0))
            x_right = int(data.get("x_right", 0))
            confidence = float(data.get("confidence", 0.0))
            if x_right <= x_left or x_right <= 0:
                return None
            if confidence < 0.3:
                return None

            return {
                "header_text": str(data.get("header_text", "")).strip(),
                "x_left": max(0, x_left),
                "x_right": min(image_width, x_right),
                "confidence": confidence,
            }
        except Exception:
            return None
    
    def _validate_campaign(self, campaign: dict, ocr_text: str) -> bool:
        """Validate that AI output is plausible and present in OCR text."""
        from difflib import SequenceMatcher

        campaign_name = campaign.get('campaign', '')
        amount = campaign.get('amount', 0)

        if not campaign_name or len(campaign_name) < 5:
            return False

        ocr_lower = ocr_text.lower()
        campaign_lower = campaign_name.lower()

        if campaign_lower not in ocr_lower:
            best_ratio = 0.0
            for line in ocr_text.split('\n'):
                line_lower = line.lower().strip()
                if len(line_lower) < 5:
                    continue
                ratio = SequenceMatcher(None, campaign_lower, line_lower).ratio()
                if ratio > best_ratio:
                    best_ratio = ratio
            if best_ratio < 0.6:
                return False

        if amount < 0:
            return False
        if amount > 10_000_000_000:
            return False

        if 'category' not in campaign or not campaign['category']:
            return False

        return True

    def _build_prompt(self, ocr_text: str) -> str:
        """Build extraction prompt for Gemini."""
        return f"""You are given OCR text from an ad manager table.
Extract campaign name, spend amount, and category.
Return JSON array only.

Rules:
1. campaign
- Use names that actually appear in OCR text.
- Typical prefixes: kk_, tik_, gfa_, fb_, meta_, moc_.

2. category
- Split campaign by '_' or '-'.
- Priority: dm, isa, an.
- If unclear, use unknown.

3. amount
- Pick spend-like amount from the same row.

- Exclude budget/cpc/cpm/impressions/clicks.
- Return integer without comma/currency symbols.

Output format:
[{{"campaign":"...", "amount":123456, "category":"dm"}}]

OCR TEXT:
```text
{ocr_text[:15000]}
```"""

    def _parse_ai_response(self, response_text: str) -> List[Dict]:
        """Parse Gemini response and keep only valid campaign items."""
        original_text = response_text

        try:
            response_text = response_text.strip()
            if response_text.startswith('```'):
                lines = response_text.split('\n')
                response_text = '\n'.join(lines[1:-1])

            campaigns = json.loads(response_text)
            if not isinstance(campaigns, list):
                return []

            valid_campaigns = []
            for camp in campaigns:
                if isinstance(camp, dict) and 'campaign' in camp and 'amount' in camp and 'category' in camp:
                    valid_campaigns.append(camp)

            print(f"[AI] Parsed campaigns: {len(valid_campaigns)}")
            return valid_campaigns

        except json.JSONDecodeError as e:
            print(f"[WARN] JSON parse failed: {e}")
            json_match = re.search(r'\[.*\]', original_text, re.DOTALL)
            if json_match:
                try:
                    extracted_json = json_match.group(0)
                    campaigns = json.loads(extracted_json)
                    valid_campaigns = []
                    for camp in campaigns:
                        if isinstance(camp, dict) and 'campaign' in camp and 'amount' in camp and 'category' in camp:
                            valid_campaigns.append(camp)
                    return valid_campaigns
                except (TypeError, ValueError, json.JSONDecodeError):
                    return []
            return []


class SmartOCRMatcher:
    """
    
    """
    
    @staticmethod
    def find_campaign_in_ocr(campaign_name: str, text_data: List[Dict], 
                            excluded_items: set = None) -> Optional[Dict]:
        """
        
        
        Args:
            
            
            
        
        Returns:
            
        """
        from difflib import SequenceMatcher
        
        if excluded_items is None:
            excluded_items = set()
        
        # cleaned comment
        search_name = campaign_name
        if campaign_name.startswith("Instagram -"):
            search_name = campaign_name.replace("Instagram - ", "").strip()
        
        search_lower = search_name.lower()
        
        # cleaned comment
        for item in text_data:
            item_id = id(item)
            if item_id in excluded_items:
                continue
            if search_lower == item['text'].lower():
                return item
        
        # cleaned comment
        best_match = None
        best_ratio = 0
        
        for item in text_data:
            item_id = id(item)
            if item_id in excluded_items:
                continue
            
            ratio = SequenceMatcher(None, 
                                   search_lower, 
                                   item['text'].lower()).ratio()
            
            if ratio > best_ratio and ratio >= 0.90:
                best_ratio = ratio
                best_match = item
        
        if best_match:
            return best_match
        
        # cleaned comment
        search_parts = [p for p in re.split(r'[_\-\s]+', search_lower) if len(p) >= 2]
        best_match = None
        best_key = None

        for item in text_data:
            item_id = id(item)
            if item_id in excluded_items:
                continue

            item_lower = item['text'].lower()
            item_parts = [p for p in re.split(r'[_\-\s]+', item_lower) if len(p) >= 2]
            if not item_parts:
                continue

            overlap = len(set(search_parts) & set(item_parts))
            ratio = SequenceMatcher(None, search_lower, item_lower).ratio()
            if overlap >= 4 and ratio >= 0.62:
                key = (overlap, ratio, int(item.get('left', 0)))
                if best_key is None or key > best_key:
                    best_key = key
                    best_match = item

        if best_match is not None:
            return best_match
        
        # cleaned comment
        combined_match = SmartOCRMatcher._find_by_combining_fragments(
            search_name, text_data, excluded_items
        )
        if combined_match:
            return combined_match
        
        # cleaned comment
        search_words = [w for w in re.split(r'[_\-\s]+', search_lower) if len(w) >= 3]
        
        for item in text_data:
            item_id = id(item)
            if item_id in excluded_items:
                continue
            
            item_lower = item['text'].lower()
            matches = sum(1 for word in search_words if word in item_lower)
            if matches >= min(2, len(search_words)):
                return item
        
        return None
    
    @staticmethod
    def _find_by_combining_fragments(campaign_name: str, text_data: List[Dict], 
                                    excluded_items: set) -> Optional[Dict]:
        """
        
        
        Args:
            
            
            
        Returns:
            Matched OCR item (left-most fragment anchor) or None.
        """
        campaign_lower = campaign_name.lower()
        
        # cleaned comment
        rows = {}
        for item in text_data:
            if id(item) in excluded_items:
                continue
            
            y = item['top']
            found_y = None
            
            for existing_y in rows.keys():
                if abs(y - existing_y) <= 10:
                    found_y = existing_y
                    break
            
            if found_y is not None:
                rows[found_y].append(item)
            else:
                rows[y] = [item]
        
        # cleaned comment
        for row_items in rows.values():
            # cleaned comment
            sorted_items = sorted(row_items, key=lambda x: x['left'])
            
            # cleaned comment
            for i in range(len(sorted_items) - 1):
                item1, item2 = sorted_items[i], sorted_items[i + 1]
                
                # cleaned comment
                if abs(item2['left'] - (item1['left'] + item1['width'])) < 100:
                    combined = (item1['text'] + item2['text']).replace('|', '_').replace(' ', '')
                    
                    if campaign_lower in combined.lower():
                        return item1  # Use left-most fragment as box anchor.
            
            # cleaned comment
            for i in range(len(sorted_items) - 2):
                item1, item2, item3 = sorted_items[i], sorted_items[i + 1], sorted_items[i + 2]
                
                combined = (item1['text'] + item2['text'] + item3['text']).replace('|', '_').replace(' ', '')
                
                if campaign_lower in combined.lower():
                    return item1  # Use left-most fragment as box anchor.
            
            # cleaned comment
            for i in range(len(sorted_items) - 3):
                item1, item2, item3, item4 = sorted_items[i:i+4]
                
                combined = (item1['text'] + item2['text'] + item3['text'] + item4['text']).replace('|', '_').replace(' ', '')
                
                if campaign_lower in combined.lower():
                    return item1  # Use left-most fragment as box anchor.
        
        return None
    
    @staticmethod
    def find_amount_in_row(amount: float, row_items: List[Dict], tolerance: float = 0.25) -> Optional[Dict]:
        """
        
        
        Args:
            
            
        
        Returns:
            
        """
        # cleaned comment
        if amount == 0:
            # cleaned comment
            for item in row_items:
                if item['text'].strip() in ['0', '-', '0,000']:
                    return item
            return None
        
        candidates = []
        
        for item in row_items:
            text = item['text']
            
            # cleaned comment
            comma_nums = re.findall(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?', text)
            for num_str in comma_nums:
                try:
                    value = float(num_str.replace(',', ''))
                    diff = abs(value - amount) / amount if amount > 0 else 0
                    if diff <= tolerance:
                        candidates.append((item, value, diff))
                except (TypeError, ValueError):
                    pass
            
            # cleaned comment
            plain_nums = re.findall(r'\d{5,}', text)
            for num_str in plain_nums:
                try:
                    value = float(num_str)
                    diff = abs(value - amount) / amount if amount > 0 else 0
                    if diff <= tolerance:
                        candidates.append((item, value, diff))
                except (TypeError, ValueError):
                    pass
            
            # cleaned comment
            decimal_nums = re.findall(r'\d+\.\d+', text)
            for num_str in decimal_nums:
                try:
                    value = float(num_str)
                    # cleaned comment
                    int_value = int(value)
                    
                    # cleaned comment
                    diff = abs(value - amount) / amount if amount > 0 else 0
                    if diff <= tolerance:
                        candidates.append((item, value, diff))
                    
                    # cleaned comment
                    diff_int = abs(int_value - amount) / amount if amount > 0 else 0
                    if diff_int <= tolerance:
                        candidates.append((item, int_value, diff_int))
                except (TypeError, ValueError):
                    pass
        
        # cleaned comment
        if not candidates:
            # cleaned comment
            sorted_items = sorted(row_items, key=lambda x: x['left'])
            
            # cleaned comment
            for i in range(len(sorted_items) - 1):
                item1 = sorted_items[i]
                item2 = sorted_items[i + 1]
                
                # cleaned comment
                if abs(item2['left'] - (item1['left'] + item1['width'])) < 50:
                    # cleaned comment
                    combined = item1['text'] + item2['text']
                    
                    # cleaned comment
                    nums = re.findall(r'\d+(?:,\d{3})*(?:\.\d+)?', combined)
                    for num_str in nums:
                        try:
                            value = float(num_str.replace(',', ''))
                            diff = abs(value - amount) / amount if amount > 0 else 0
                            if diff <= tolerance:
                                # cleaned comment
                                candidates.append((item2, value, diff))
                        except (TypeError, ValueError):
                            pass
        
        # cleaned comment
        if candidates:
            best = min(candidates, key=lambda x: x[2])
            return best[0]
        
        return None
    
    @staticmethod
    def group_ocr_by_row(text_data: List[Dict], y_tolerance: int = 10) -> Dict[int, List[Dict]]:
        """
        
        Args:
            
            
        
        Returns:
            
        """
        rows = {}
        
        for item in text_data:
            y = item['top']
            
            # cleaned comment
            found_y = None
            for existing_y in rows.keys():
                if abs(y - existing_y) <= y_tolerance:
                    found_y = existing_y
                    break
            
            if found_y is not None:
                rows[found_y].append(item)
            else:
                rows[y] = [item]
        
        return rows


# ============================================================================
# cleaned comment
# ============================================================================

class ImprovedHybridAnalyzer:
    """Hybrid analyzer that combines legacy and AI-based workflows."""
    
    def __init__(self, input_dir: str = 'input', output_dir: str = 'output', 
                 api_key: str = None, use_ai: bool = True):
        # cleaned comment
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "campaign_analyzer",
            os.path.join(os.path.dirname(__file__), "Campaign_analyzer.py")
        )
        campaign_analyzer_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(campaign_analyzer_module)
        CampaignAnalyzer = campaign_analyzer_module.CampaignAnalyzer
        self.legacy_analyzer = CampaignAnalyzer(input_dir, output_dir)
        
        # AI analyzer toggle
        self.use_ai = use_ai
        if use_ai:
            try:
                self.ai_analyzer = ImprovedAICampaignAnalyzer(api_key)
                self.ocr_matcher = SmartOCRMatcher()
                print("[OK] improved AI mode enabled")
            except Exception as e:
                print("[INFO]")
                self.use_ai = False
    
    def _preprocess_image_for_ocr(self, image: Image.Image) -> Image.Image:
        """Image preprocessing for better OCR quality."""
        from PIL import ImageEnhance, ImageFilter, ImageOps
        import numpy as np
        
        # cleaned comment
        if image.mode == 'RGBA':
            # cleaned comment
            background = Image.new('RGB', image.size, (255, 255, 255))
            background.paste(image, mask=image.split()[3])
            image = background
            print(f"    [PREP] RGBA -> RGB")
        elif image.mode != 'RGB':
            image = image.convert('RGB')
        
        # cleaned comment
        img_array = np.array(image)
        avg_brightness = np.mean(img_array)
        
        if avg_brightness < 100:  # dark image
            # cleaned comment
            image = ImageOps.invert(image)
            print("[INFO]")
        
        # cleaned comment
        
        # cleaned comment
        enhancer = ImageEnhance.Contrast(image)
        image = enhancer.enhance(3.0)  # increased contrast
        
        # cleaned comment
        threshold = 140
        image = image.point(lambda x: 255 if x > threshold else 0)
        print("[WARN] runtime message")
        
        # cleaned comment
        if image.width < 3000:
            scale = 3.0
            new_size = (int(image.width * scale), int(image.height * scale))
            image = image.resize(new_size, Image.Resampling.LANCZOS)
            print("[INFO]")
        
        # cleaned comment
        if image.width > 200 and image.height > 200:
            image = image.filter(ImageFilter.MedianFilter(size=3))
        
        return image
    
    def _extract_campaigns_with_regex(self, ocr_text: str) -> List[Dict]:
        """Regex fallback when AI extraction returns nothing."""
        campaigns = []
        
        # cleaned comment
        # cleaned comment
        pattern = r'\b([a-z]{2,3}_[a-z0-9_\-]+(?:_\d+)?)\b'
        matches = re.findall(pattern, ocr_text, re.IGNORECASE)
        
        # Deduplicate candidates.
        seen = set()
        for match in matches:
            match_lower = match.lower()
            # cleaned comment
            if len(match) >= 8 and match.count('_') >= 2 and match_lower not in seen:
                if not self._is_likely_campaign_name_token(match):
                    continue
                seen.add(match_lower)
                category = self._infer_category_from_campaign_name(match, fallback='unknown')
                if category == 'unknown':
                    # Skip weak/truncated fallback candidates that produce unstable colors.
                    continue
                
                # cleaned comment
                campaigns.append({
                    'campaign': match,
                    'amount': 0,
                    'category': category
                })
        
        return campaigns

    def _is_likely_campaign_name_token(self, name: str) -> bool:
        """Gate regex fallback candidates to avoid short/truncated noise tokens."""
        text = str(name or '').lower().strip()
        if not text:
            return False

        underscore_count = text.count('_')
        prefixes = ('kk_', 'tik_', 'gfa_', 'fb_', 'meta_', 'moc_')
        if text.startswith(prefixes):
            # Full campaign names have richer structure than 'tik_m_app_aos'.
            return underscore_count >= 5

        first = re.split(r'[_\-\s]+', text)[0] if text else ''
        if first in {'dm', 'isa', 'an'}:
            # Allow truncated middle-part names only for core categories.
            return underscore_count >= 3

        return False

    def _infer_category_from_campaign_name(self, campaign_name: str, fallback: str = 'unknown') -> str:
        """Infer category robustly from possibly-truncated campaign names."""
        name = str(campaign_name or '').lower().replace('.', '_').strip()
        fb = str(fallback or '').lower().strip() or 'unknown'
        if not name:
            return fb

        # Prefer base categories first for stable color mapping.
        base_priority = ['dm', 'isa', 'an']
        parts = [p for p in re.split(r'[_\-\s]+', name) if p]

        for cat in base_priority:
            if cat in parts:
                return cat

        banned = {
            'm', 'app', 'aos', 'ios', 'non', 'unknown',
            # media/prefix tokens are not categories
            'tik', 'kk', 'fb', 'gfa', 'meta', 'moc', 'instagram'
        }

        # Legacy parser for well-formed names.
        parsed = str(self.legacy_analyzer.parse_campaign_name(name) or '').lower().strip()
        if parsed and parsed not in banned and not parsed.isdigit():
            return parsed

        # Typical table format: ... _aos|ios_<category>_...
        for platform in ('aos', 'ios'):
            if platform in parts:
                idx = parts.index(platform)
                if idx + 1 < len(parts):
                    cand = parts[idx + 1]
                    if cand and cand not in banned and not cand.isdigit():
                        return cand

        # Truncated names often begin directly with category.
        if parts:
            first = parts[0]
            if first and first not in banned and not first.isdigit():
                return first

        if fb and fb not in banned and not fb.isdigit():
            return fb
        return 'unknown'

    def _find_cost_column_by_keywords(
        self,
        text_data: List[Dict],
        image_width: int,
        image_height: int
    ) -> Optional[Dict]:
        """Fallback heuristic for cost column detection."""
        keywords = [
            "cost", "spend", "expense", "finalcost",
            "비용", "광고비", "최종비용", "집행비", "소진금액"
        ]
        # Header is selected by y-position, so use image height (not width).
        top_band = max(120, int(image_height * 0.18))
        header_tokens = [
            item for item in text_data
            if item.get("top", 999999) <= top_band and str(item.get("text", "")).strip()
        ]
        if not header_tokens:
            header_tokens = sorted(text_data, key=lambda x: x.get("top", 0))[:80]

        matches = []
        for item in header_tokens:
            raw = str(item.get("text", "")).strip()
            normalized = re.sub(r"[^0-9a-zA-Z가-힣]", "", raw).lower()
            if not normalized:
                continue
            if any(k in normalized for k in keywords):
                left = int(item.get("left", 0))
                right = left + int(item.get("width", 0))
                matches.append((left, right, raw))

        if not matches:
            return None

        # Prefer right-most header-like token (cost columns are usually right-side metrics).
        best = max(matches, key=lambda x: x[1])
        best_left, best_right, best_text = best

        # Estimate right boundary by next header start on same top band.
        sibling_headers = sorted(
            [
                (
                    int(item.get("left", 0)),
                    int(item.get("left", 0)) + int(item.get("width", 0))
                )
                for item in header_tokens
            ],
            key=lambda x: x[0]
        )
        next_left = None
        for left, _ in sibling_headers:
            if left > best_right + 10:
                next_left = left
                break

        if next_left is not None:
            x_right = max(best_right + 10, next_left - 8)
        else:
            x_right = best_right + 110

        return {
            "header_text": best_text,
            "x_left": max(0, best_left - 8),
            "x_right": min(image_width, x_right),
            "confidence": 0.5,
        }

    def _infer_cost_column_from_neighbor_headers(
        self,
        text_data: List[Dict],
        image_width: int,
        image_height: int
    ) -> Optional[Dict]:
        """Infer cost column when explicit cost keyword is missing."""
        top_band = max(120, int(image_height * 0.2))
        header_tokens = [
            item for item in text_data
            if item.get("top", 999999) <= top_band and str(item.get("text", "")).strip()
        ]
        if not header_tokens:
            return None

        def norm(s: str) -> str:
            return re.sub(r"[^0-9a-zA-Z가-힣]", "", s).lower()

        budget = None
        cpc = None
        for item in header_tokens:
            t = norm(str(item.get("text", "")))
            left = int(item.get("left", 0))
            right = left + int(item.get("width", 0))
            if not budget and ("budget" in t or "예산" in t):
                budget = (left, right)
            if not cpc and "cpc" in t:
                cpc = (left, right)

        if cpc and budget:
            x_left = budget[1] + 8
            x_right = cpc[0] - 8
            if x_right - x_left >= 30:
                return {
                    "header_text": "inferred_cost_between_budget_and_cpc",
                    "x_left": max(0, x_left),
                    "x_right": min(image_width, x_right),
                    "confidence": 0.45,
                }

        if cpc:
            # Fallback: cost is usually immediately left of CPC.
            x_right = cpc[0] - 8
            x_left = x_right - max(100, int(image_width * 0.08))
            if x_right - x_left >= 30:
                return {
                    "header_text": "inferred_cost_left_of_cpc",
                    "x_left": max(0, x_left),
                    "x_right": min(image_width, x_right),
                    "confidence": 0.4,
                }
        return None

    def _normalize_cost_column(self, cost_column: Optional[Dict], image_width: int) -> Optional[Dict]:
        if not cost_column:
            return None
        x_left = int(cost_column.get("x_left", 0))
        x_right = int(cost_column.get("x_right", 0))
        x_left = max(0, min(image_width - 1, x_left))
        x_right = max(x_left + 25, min(image_width, x_right))

        # Ensure practical width so spend numbers are included.
        min_width = max(70, int(image_width * 0.06))
        if (x_right - x_left) < min_width:
            x_left = max(0, x_right - min_width)

        # Prevent overly wide range that swallows neighboring columns (e.g., impressions).
        max_width = int(image_width * 0.24)
        if (x_right - x_left) > max_width:
            x_right = x_left + max_width

        cost_column["x_left"] = x_left
        cost_column["x_right"] = x_right
        return cost_column

    def _tokens_in_cost_column(self, row_items: List[Dict], cost_column: Optional[Dict]) -> List[Dict]:
        if not cost_column:
            return row_items
        x_left = int(cost_column["x_left"])
        x_right = int(cost_column["x_right"])
        scoped = []
        for item in row_items:
            item_left = int(item.get("left", 0))
            item_right = item_left + int(item.get("width", 0))
            center_x = (item_left + item_right) // 2
            if x_left <= center_x <= x_right:
                scoped.append(item)
        return scoped

    def _find_amount_from_cost_column(
        self,
        row_items: List[Dict],
        cost_column: Optional[Dict],
        target_amount: Optional[float] = None
    ) -> Optional[Dict]:
        """
        Fallback selector inside cost column.
        - if target_amount is given: choose value closest to target
        - else: choose largest plausible value
        """
        scoped = self._tokens_in_cost_column(row_items, cost_column)
        if not scoped:
            return None

        scoped_sorted = sorted(scoped, key=lambda x: int(x.get("left", 0)))

        def has_currency_hint(item: Dict) -> bool:
            text = str(item.get("text", "")).lower()
            if any(k in text for k in ["krw", "원", "usd", "$", "eur", "jpy"]):
                return True
            item_left = int(item.get("left", 0))
            item_right = item_left + int(item.get("width", 0))
            for other in scoped_sorted:
                if other is item:
                    continue
                otext = str(other.get("text", "")).lower()
                if not any(k in otext for k in ["krw", "원", "usd", "$", "eur", "jpy"]):
                    continue
                o_left = int(other.get("left", 0))
                gap = o_left - item_right
                if -12 <= gap <= 90:
                    return True
            return False

        col_center = None
        if cost_column:
            col_center = (int(cost_column.get("x_left", 0)) + int(cost_column.get("x_right", 0))) / 2.0

        candidates = []
        for item in scoped:
            text = str(item.get("text", ""))
            nums = re.findall(r'\d{1,3}(?:,\d{3})+|\d{5,}', text)
            for num in nums:
                try:
                    value = int(num.replace(',', ''))
                except ValueError:
                    continue
                # Ignore tiny numbers that are unlikely to be spend.
                if value < 1000:
                    continue
                left = int(item.get("left", 0))
                right = left + int(item.get("width", 0))
                center_x = (left + right) / 2.0
                currency_hint = has_currency_hint(item)
                x_dist = abs(center_x - col_center) if col_center is not None else 0.0
                candidates.append((item, value, x_dist, currency_hint, center_x))

        if not candidates:
            return None

        if target_amount is not None and target_amount > 0:
            try:
                target = float(target_amount)
            except (TypeError, ValueError):
                target = 0.0
            if target > 0:
                # Keep wide tolerance as fallback, then pick closest.
                near = []
                for item, value, x_dist, currency_hint, _ in candidates:
                    diff_ratio = abs(value - target) / target
                    if diff_ratio <= 0.45:
                        near.append((item, value, diff_ratio, x_dist, currency_hint))
                if near:
                    # Prefer amount-accuracy first, then column proximity, then currency-adjacent token.
                    best = min(near, key=lambda x: (x[2], x[3], 0 if x[4] else 1))
                    return best[0]

        # No target amount: prefer column-proximate + currency-adjacent candidate.
        best_item, _, _, _, _ = min(
            candidates,
            key=lambda x: (x[2], 0 if x[3] else 1, -x[1], x[4])
        )
        return best_item

    def _row_has_spend_like_number(
        self,
        row_items: List[Dict],
        cost_column: Optional[Dict],
        boundary_x: Optional[int]
    ) -> bool:
        scoped = self._tokens_in_cost_column(row_items, cost_column)
        if not scoped:
            scoped = self._tokens_left_of_boundary(row_items, boundary_x)
        if not scoped:
            scoped = row_items

        for item in scoped:
            text = str(item.get("text", ""))
            nums = re.findall(r'\d{1,3}(?:,\d{3})+|\d{5,}', text)
            for num in nums:
                try:
                    value = int(num.replace(',', ''))
                except ValueError:
                    continue
                if value >= 10000:
                    return True
        return False

    def _row_contains_keywords(self, row_items: List[Dict], keywords: List[str]) -> bool:
        text = " ".join(str(item.get("text", "")).lower() for item in row_items)
        return any(k.lower() in text for k in keywords)

    def _campaign_left_anchor(self, row_items: List[Dict], campaign_item: Dict) -> int:
        """
        Find a stable left anchor for campaign name within the same row.
        OCR often splits campaign names into adjacent fragments, so this walks
        left across nearby campaign-like tokens.
        """
        if not row_items or not campaign_item:
            return int(campaign_item.get("left", 0)) if campaign_item else 0

        sorted_items = sorted(row_items, key=lambda x: int(x.get("left", 0)))

        target_idx = None
        for i, item in enumerate(sorted_items):
            if item is campaign_item:
                target_idx = i
                break
        if target_idx is None:
            for i, item in enumerate(sorted_items):
                if (
                    str(item.get("text", "")) == str(campaign_item.get("text", ""))
                    and int(item.get("left", 0)) == int(campaign_item.get("left", 0))
                    and int(item.get("top", 0)) == int(campaign_item.get("top", 0))
                ):
                    target_idx = i
                    break
        if target_idx is None:
            return int(campaign_item.get("left", 0))

        def is_campaign_like(text: str) -> bool:
            t = str(text or "").strip().lower()
            if not t:
                return False
            # Keep alpha/underscore/hyphen heavy fragments, avoid status/numeric cells.
            if any(k in t for k in ["active", "paused", "krw", "all"]):
                return False
            if t.replace(",", "").replace(".", "").isdigit():
                return False
            return bool(re.search(r"[a-z]", t)) and ("_" in t or "-" in t or len(t) >= 6)

        anchor_left = int(sorted_items[target_idx].get("left", 0))
        current_left = anchor_left

        for i in range(target_idx - 1, -1, -1):
            prev = sorted_items[i]
            curr = sorted_items[i + 1]
            prev_left = int(prev.get("left", 0))
            prev_right = prev_left + int(prev.get("width", 0))
            curr_left = int(curr.get("left", 0))
            gap = curr_left - prev_right

            if gap > 110:
                break
            if not is_campaign_like(prev.get("text", "")):
                break

            anchor_left = min(anchor_left, prev_left)
            current_left = prev_left

        return int(anchor_left)

    def _find_header_left_by_keywords(
        self,
        text_data: List[Dict],
        image_height: int,
        keywords: List[str]
    ) -> Optional[int]:
        from difflib import SequenceMatcher

        top_band = max(120, int(image_height * 0.2))
        matches = []
        norm_keywords = [
            re.sub(r"[^0-9a-zA-Z가-힣]", "", str(k)).lower()
            for k in keywords
        ]
        for item in text_data:
            if item.get("top", 999999) > top_band:
                continue
            raw = str(item.get("text", "")).strip()
            if not raw:
                continue
            normalized = re.sub(r"[^0-9a-zA-Z가-힣]", "", raw).lower()
            if not normalized:
                continue
            hit = False
            for k in norm_keywords:
                if not k:
                    continue
                if k in normalized or normalized in k:
                    hit = True
                    break
                # OCR typo tolerance for header tokens.
                if len(normalized) >= 4 and SequenceMatcher(None, normalized, k).ratio() >= 0.72:
                    hit = True
                    break
            if hit:
                matches.append(int(item.get("left", 0)))
        return min(matches) if matches else None

    def _tokens_left_of_boundary(self, row_items: List[Dict], boundary_x: Optional[int]) -> List[Dict]:
        if boundary_x is None:
            return row_items
        scoped = []
        for item in row_items:
            item_left = int(item.get("left", 0))
            item_right = item_left + int(item.get("width", 0))
            center_x = (item_left + item_right) // 2
            if center_x <= boundary_x:
                scoped.append(item)
        return scoped

    def _row_currency_hint(self, row_items: List[Dict], target_item: Dict) -> bool:
        currency_keywords = ["krw", "원", "usd", "$", "eur", "jpy"]
        text = str(target_item.get("text", "")).strip().lower()
        if any(k in text for k in currency_keywords):
            return True

        t_left = int(target_item.get("left", 0))
        t_right = t_left + int(target_item.get("width", 0))
        for item in row_items:
            if item is target_item:
                continue
            s = str(item.get("text", "")).strip().lower()
            if not s or not any(k in s for k in currency_keywords):
                continue
            left = int(item.get("left", 0))
            right = left + int(item.get("width", 0))
            if -20 <= (left - t_right) <= 90 or -20 <= (t_left - right) <= 90:
                return True
        return False

    def _collect_row_amount_candidates(
        self,
        row_items: List[Dict],
        boundary_x: Optional[int]
    ) -> List[Dict]:
        scoped = self._tokens_left_of_boundary(row_items, boundary_x)
        if not scoped:
            scoped = row_items

        candidates: List[Dict] = []
        for item in scoped:
            text = str(item.get("text", ""))
            nums = re.findall(r'\d{1,3}(?:,\d{3})+|\d{5,}', text)
            if not nums:
                continue
            left = int(item.get("left", 0))
            right = left + int(item.get("width", 0))
            center = (left + right) / 2.0
            currency_hint = self._row_currency_hint(scoped, item)
            for num in nums:
                try:
                    value = int(num.replace(',', ''))
                except ValueError:
                    continue
                if value < 1000:
                    continue
                candidates.append(
                    {
                        "item": item,
                        "value": value,
                        "center": center,
                        "left": left,
                        "right": right,
                        "currency_hint": currency_hint,
                    }
                )
        return candidates

    def _estimate_spend_center_x(
        self,
        rows: Dict[int, List[Dict]],
        boundary_x: Optional[int],
        cost_column: Optional[Dict]
    ) -> Optional[float]:
        col_center = None
        if cost_column:
            col_center = (
                int(cost_column.get("x_left", 0)) + int(cost_column.get("x_right", 0))
            ) / 2.0

        centers: List[float] = []
        for row_items in rows.values():
            candidates = self._collect_row_amount_candidates(row_items, boundary_x)
            if not candidates:
                continue
            # Prefer currency-adjacent + higher values (spend-like).
            best = min(
                candidates,
                key=lambda c: (
                    0 if c["currency_hint"] else 1,
                    -c["value"],
                    abs(c["center"] - col_center) if col_center is not None else 0.0,
                ),
            )
            if best["value"] >= 10000:
                centers.append(float(best["center"]))

        if not centers:
            return col_center
        centers.sort()
        return centers[len(centers) // 2]

    def _choose_amount_candidate_by_rules(
        self,
        row_items: List[Dict],
        target_amount: float,
        boundary_x: Optional[int],
        spend_center_x: Optional[float],
        cost_column: Optional[Dict],
    ) -> Optional[Dict]:
        candidates = self._collect_row_amount_candidates(row_items, boundary_x)
        if not candidates:
            return None

        col_center = None
        if cost_column:
            col_center = (
                int(cost_column.get("x_left", 0)) + int(cost_column.get("x_right", 0))
            ) / 2.0
        x_ref = spend_center_x if spend_center_x is not None else col_center

        def score(c: Dict) -> float:
            x_penalty = abs(c["center"] - x_ref) if x_ref is not None else 0.0
            target_penalty = 0.0
            if target_amount and target_amount > 0:
                target_penalty = abs(c["value"] - float(target_amount)) / float(target_amount) * 220.0
            currency_penalty = 0.0 if c["currency_hint"] else 35.0
            return x_penalty + target_penalty + currency_penalty

        best = min(candidates, key=score)
        return best["item"]

    def _find_row_cost_extent_right(
        self,
        row_items: List[Dict],
        boundary_x: Optional[int],
        base_item: Optional[Dict] = None
    ) -> Optional[int]:
        """
        Estimate right-most x for the spend cell in a row.
        Includes adjacent currency token (e.g., KRW) when present.
        """
        if not row_items:
            return None

        # Keep strict boundary for numbers, but allow slight overlap for currency tail tokens.
        if boundary_x is None:
            scoped = list(row_items)
        else:
            scoped = []
            for item in row_items:
                left = int(item.get("left", 0))
                right = left + int(item.get("width", 0))
                center = (left + right) // 2
                if center <= int(boundary_x) or left <= int(boundary_x) + 14:
                    scoped.append(item)
            if not scoped:
                scoped = list(row_items)

        numeric_candidates = []
        for item in scoped:
            text = str(item.get("text", "")).strip()
            if not text:
                continue
            if re.search(r'\d{1,3}(?:,\d{3})+|\d{5,}', text):
                left = int(item.get("left", 0))
                right = left + int(item.get("width", 0))
                numeric_candidates.append((item, left, right))

        if not numeric_candidates:
            return None

        # Anchor around matched amount token when available.
        if base_item:
            base_left_hint = int(base_item.get("left", 0))
            base_right_hint = base_left_hint + int(base_item.get("width", 0))

            nearest = min(
                numeric_candidates,
                key=lambda x: abs(((x[1] + x[2]) // 2) - ((base_left_hint + base_right_hint) // 2))
            )
            _, _, base_right = nearest
        else:
            # Conservative fallback: avoid using far-right metrics.
            _, _, base_right = min(numeric_candidates, key=lambda x: x[1])
        extent_right = base_right

        currency_keywords = ["krw", "원", "usd", "$", "eur", "jpy"]
        for item in sorted(scoped, key=lambda x: int(x.get("left", 0))):
            text = str(item.get("text", "")).strip().lower()
            if not text:
                continue
            if not any(k in text for k in currency_keywords):
                continue
            left = int(item.get("left", 0))
            right = left + int(item.get("width", 0))
            # Currency token is usually right-adjacent to amount.
            if -10 <= (left - base_right) <= 90:
                extent_right = max(extent_right, right)

        # OCR sometimes splits "KRW" into tiny fragments like "K" / "RW" / "W".
        # Extend a little more for adjacent short alphabetic tokens.
        current_right = extent_right
        tail_added = 0
        for item in sorted(scoped, key=lambda x: int(x.get("left", 0))):
            left = int(item.get("left", 0))
            right = left + int(item.get("width", 0))
            if right <= base_right:
                continue
            if left < current_right - 8:
                continue
            if left - current_right > 46:
                if tail_added > 0:
                    break
                continue

            raw = str(item.get("text", "")).strip()
            if not raw or re.search(r"\d", raw):
                if tail_added > 0:
                    break
                continue
            norm = re.sub(r"[^a-zA-Z가-힣]", "", raw).lower()
            if not norm:
                continue

            is_currency_fragment = (
                norm in {"k", "kr", "rw", "w", "krw", "won", "원"}
                or bool(re.fullmatch(r"[a-z]{1,3}", norm))
            )
            if not is_currency_fragment:
                if tail_added > 0:
                    break
                continue

            extent_right = max(extent_right, right)
            current_right = max(current_right, right)
            tail_added += 1
            if tail_added >= 3:
                break

        return extent_right

    def _detect_cost_column_range(
        self,
        text_data: List[Dict],
        image_width: int,
        image_height: int
    ) -> Optional[Dict]:
        """Detect cost column range using AI first, then keyword fallback."""
        ai_result = None
        if getattr(self, "use_ai", False) and getattr(self, "ai_analyzer", None):
            ai_result = self.ai_analyzer.detect_cost_column_with_ai(text_data, image_width)
        if ai_result:
            return self._normalize_cost_column(ai_result, image_width)
        fallback = self._find_cost_column_by_keywords(text_data, image_width, image_height)
        if fallback:
            return self._normalize_cost_column(fallback, image_width)
        inferred = self._infer_cost_column_from_neighbor_headers(text_data, image_width, image_height)
        return self._normalize_cost_column(inferred, image_width)
    
    def process_image_with_ai(self, image_path: str, filename: str):
        """Process an image file with AI + OCR matching."""
        import pytesseract
        from PIL import ImageDraw
        
        print("[INFO]")
        
        # 1. Load source image
        image = Image.open(image_path)
        
        # Preprocess image for OCR
        processed_image = self._preprocess_image_for_ocr(image)
        
        # cleaned comment
        # cleaned comment
        # cleaned comment
        ocr_config = '--psm 6 --oem 1 -c tessedit_char_whitelist=0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-., '
        
        print("[INFO]")
        ocr_data = pytesseract.image_to_data(
            processed_image, 
            lang='kor+eng',  # 헤더(비용/광고비/cost) 인식을 위해 한영 혼합
            config=ocr_config,
            output_type=pytesseract.Output.DICT
        )
        
        # cleaned comment
        scale_x = image.width / processed_image.width
        scale_y = image.height / processed_image.height
        
        # OCR results with coordinate normalization and de-duplication.
        text_data = []
        full_text_lines = []
        token_keys = set()

        def _append_token(text: str, left: int, top: int, width: int, height: int):
            text = (text or "").strip()
            if not text:
                return
            key = (text, int(left), int(top))
            if key in token_keys:
                return
            token_keys.add(key)
            text_data.append({
                'text': text,
                'left': int(left),
                'top': int(top),
                'width': int(width),
                'height': int(height)
            })
            full_text_lines.append(text)

        for i in range(len(ocr_data['text'])):
            try:
                conf = float(ocr_data['conf'][i])
            except (TypeError, ValueError):
                conf = -1.0
            text = ocr_data['text'][i]
            if conf > 10:
                _append_token(
                    text,
                    int(ocr_data['left'][i] * scale_x),
                    int(ocr_data['top'][i] * scale_y),
                    int(ocr_data['width'][i] * scale_x),
                    int(ocr_data['height'][i] * scale_y),
                )
        
        full_text = '\n'.join(full_text_lines)
        print("[INFO]")
        print(f"  [OCR] full text length: {len(full_text)}")
        
        # cleaned comment
        if len(text_data) < 20:  # sparse OCR, run extra pass
            print("[INFO]")
            ocr_config_sparse = '--psm 11 --oem 1 -c tessedit_char_whitelist=0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-., '
            
            ocr_data_sparse = pytesseract.image_to_data(
                processed_image,
                lang='kor+eng',
                config=ocr_config_sparse,
                output_type=pytesseract.Output.DICT
            )
            
            # cleaned comment
            additional_count = 0
            for i in range(len(ocr_data_sparse['text'])):
                if int(ocr_data_sparse['conf'][i]) > 10:
                    text = ocr_data_sparse['text'][i].strip()
                    before = len(text_data)
                    _append_token(
                        text,
                        int(ocr_data_sparse['left'][i] * scale_x),
                        int(ocr_data_sparse['top'][i] * scale_y),
                        int(ocr_data_sparse['width'][i] * scale_x),
                        int(ocr_data_sparse['height'][i] * scale_y),
                    )
                    if len(text_data) > before:
                        additional_count += 1
            
            if additional_count > 0:
                full_text = '\n'.join(full_text_lines)
                print("[INFO]")

        # Always run one more OCR pass on original image to recover faint numeric columns.
        print("[WARN] runtime message")
        ocr_data_original = pytesseract.image_to_data(
            image,
            lang='kor+eng',
            config='--psm 6 --oem 1',
            output_type=pytesseract.Output.DICT
        )
        recovered_count = 0
        for i in range(len(ocr_data_original['text'])):
            text = (ocr_data_original['text'][i] or "").strip()
            if not text:
                continue
            try:
                conf = float(ocr_data_original['conf'][i])
            except (TypeError, ValueError):
                conf = -1.0
            # Numeric tokens are valuable even at low confidence.
            is_numeric_like = bool(re.search(r'\d', text))
            if conf > 5 or is_numeric_like:
                before = len(text_data)
                _append_token(
                    text,
                    int(ocr_data_original['left'][i]),
                    int(ocr_data_original['top'][i]),
                    int(ocr_data_original['width'][i]),
                    int(ocr_data_original['height'][i]),
                )
                if len(text_data) > before:
                    recovered_count += 1
        if recovered_count > 0:
            full_text = '\n'.join(full_text_lines)
            print("[WARN] runtime message")
        
        print("[INFO]")
        print(f"  {full_text[:1000]}")
        if len(full_text) > 1000:
            print("[INFO]")
        print("[INFO]")
        if len(full_text) > 500:
            print(f"  ... {full_text[-500:]}")
        else:
            print(f"  {full_text}")
        
        ai_campaigns = self.ai_analyzer.analyze_campaigns_with_ai(full_text)

        # Supplement AI results with regex fallback candidates when AI misses rows.
        fallback_campaigns = self._extract_campaigns_with_regex(full_text)
        if fallback_campaigns:
            existing = {str(c.get('campaign', '')).lower() for c in ai_campaigns}
            extra = [
                c for c in fallback_campaigns
                if str(c.get('campaign', '')).lower() not in existing
            ]
            if extra:
                ai_campaigns.extend(extra)
                print(f"[AI] supplemented campaigns from regex: {len(extra)}")

        if not ai_campaigns:
            print("[INFO]")
            if fallback_campaigns:
                print("[INFO]")
                ai_campaigns = fallback_campaigns
            else:
                print("[INFO]")
                return

        # Normalize category with legacy parser so image/PDF color rules stay consistent.
        for camp in ai_campaigns:
            campaign_name = str(camp.get('campaign', '')).strip()
            ai_category = str(camp.get('category', '')).strip().lower()
            normalized_category = self._infer_category_from_campaign_name(
                campaign_name,
                fallback=ai_category or 'unknown'
            )
            if ai_category and ai_category != normalized_category:
                print(f"  [CAT] normalized: {ai_category} -> {normalized_category} ({campaign_name[:40]})")
            camp['category'] = normalized_category
        
        # cleaned comment
        rows = self.ocr_matcher.group_ocr_by_row(text_data)
        corrected_count = 0
        cost_column = self._detect_cost_column_range(text_data, image.width, image.height)
        impressions_left = self._find_header_left_by_keywords(
            text_data, image.height, ["impressions", "노출", "노출수", "impression"]
        )
        cpc_left = self._find_header_left_by_keywords(
            text_data, image.height, ["cpc"]
        )
        clicks_left = self._find_header_left_by_keywords(
            text_data, image.height, ["clicks", "클릭", "click"]
        )
        ctr_left = self._find_header_left_by_keywords(
            text_data, image.height, ["ctr"]
        )
        right_boundary_candidates = [
            v - 8 for v in [cpc_left, impressions_left, clicks_left, ctr_left] if v is not None
        ]
        boundary_hint = min(right_boundary_candidates) if right_boundary_candidates else None
        if boundary_hint is None and cost_column:
            # Conservative fallback when neighbor headers are not detected.
            boundary_hint = int(cost_column.get("x_right", 0))

        # Hard guard: cost area should not extend into impressions column.
        if cost_column:
            if boundary_hint is not None:
                boundary = int(boundary_hint)
                old_right = int(cost_column["x_right"])
                if old_right >= boundary:
                    cost_column["x_right"] = max(int(cost_column["x_left"]) + 25, boundary)
                    print(f"  [COST] clamped by neighbor column: right {old_right} -> {cost_column['x_right']}")
                    if int(cost_column["x_right"]) <= int(cost_column["x_left"]) + 10:
                        print("  [COST] invalid after clamp, disabling cost column")
                        cost_column = None
        if cost_column:
            print(
                f"  [COST] header='{cost_column.get('header_text', '')}', "
                f"x=[{cost_column['x_left']}, {cost_column['x_right']}], "
                f"confidence={cost_column.get('confidence', 0):.2f}"
            )
        else:
            boundaries = []
            if cpc_left is not None:
                boundaries.append(f"cpc:{cpc_left - 8}")
            if impressions_left is not None:
                boundaries.append(f"impr:{impressions_left - 8}")
            if clicks_left is not None:
                boundaries.append(f"clicks:{clicks_left - 8}")
            if ctr_left is not None:
                boundaries.append(f"ctr:{ctr_left - 8}")
            if boundaries:
                print(f"  [COST] fallback boundaries: {', '.join(boundaries)}")
        
        # cleaned comment
        amounts = [c['amount'] for c in ai_campaigns if c['amount'] > 0]
        if len(amounts) > 1 and len(set(amounts)) == 1:
            # cleaned comment
            print("[INFO]")
            for camp in ai_campaigns:
                camp['amount'] = 0  # reset for row-based correction
        for camp in ai_campaigns:
            if camp['amount'] == 0:
                campaign_name = camp['campaign']
                # cleaned comment
                campaign_item = self.ocr_matcher.find_campaign_in_ocr(campaign_name, text_data)
                if campaign_item:
                    # cleaned comment
                    campaign_y = campaign_item['top']
                    row_y = None
                    for y_key, items in rows.items():
                        if any(item['text'] == campaign_item['text'] for item in items):
                            row_y = y_key
                            break
                    
                    if row_y:
                        row_items = rows[row_y]
                        # cleaned comment
                        for item in row_items:
                            # cleaned comment
                            comma_nums = re.findall(r'\d{1,3}(?:,\d{3})+', item['text'])
                            # cleaned comment
                            plain_nums = re.findall(r'\d{5,}', item['text'])
                            for num_str in comma_nums + plain_nums:
                                try:
                                    value = int(num_str.replace(',', ''))
                                    # cleaned comment
                                    if value >= 100000:
                                        camp['amount'] = value
                                        corrected_count += 1
                                        print(f"    [FIX] amount corrected: {campaign_name[:40]}... -> {value:,}")
                                        break
                                except (TypeError, ValueError):
                                    pass
                            if camp['amount'] > 0:
                                break
        
        if corrected_count > 0:
            print(f"  [INFO] amount correction completed: {corrected_count}")

        # cleaned comment
        print("[INFO]")
        print(f"    [INFO] rows grouped: {len(rows)}")
        
        matched_campaigns = []
        excluded_items = set()  # track already matched OCR items
        
        for camp in ai_campaigns:
            campaign_name = camp['campaign']
            amount = camp['amount']
            category = camp['category']
            
            # cleaned comment
            campaign_item = self.ocr_matcher.find_campaign_in_ocr(
                campaign_name, text_data, excluded_items
            )
            
            if not campaign_item:
                print("[INFO]")
                continue
            
            # cleaned comment
            from difflib import SequenceMatcher
            ratio = SequenceMatcher(None, 
                                   campaign_name.lower(), 
                                   campaign_item['text'].lower()).ratio()
            
            if ratio < 1.0 and ratio >= 0.90:
                print("[INFO]")
            
            # cleaned comment
            excluded_items.add(id(campaign_item))
            
            # cleaned comment
            campaign_y = campaign_item['top']
            row_y = None
            
            for y_key, items in rows.items():
                if any(item['text'] == campaign_item['text'] for item in items):
                    row_y = y_key
                    break
            
            if row_y is None:
                print("[INFO]")
                continue
            
            row_items = rows[row_y]
            campaign_left = self._campaign_left_anchor(row_items, campaign_item)
            scoped_row_items = self._tokens_in_cost_column(row_items, cost_column)
            if not scoped_row_items:
                scoped_row_items = self._tokens_left_of_boundary(row_items, boundary_hint)
            
            # cleaned comment
            amount_item = self.ocr_matcher.find_amount_in_row(
                amount,
                scoped_row_items if scoped_row_items else row_items,
                tolerance=0.25
            )

            # If AI amount is zero, still try to find number in detected cost column.
            if not amount_item and amount == 0:
                amount_item = self._find_amount_from_cost_column(row_items, cost_column)
                if amount_item:
                    print(f"    [COST] amount recovered from cost column: {campaign_name[:40]}")
            elif not amount_item and amount > 0:
                amount_item = self._find_amount_from_cost_column(
                    row_items, cost_column, target_amount=amount
                )
                if amount_item:
                    print(f"    [COST] near-amount recovered from cost column: {campaign_name[:40]}")
            
            # cleaned comment
            if not amount_item:
                campaign_y = campaign_item['top']
                nearby_candidates = []
                
                for y_key, items in rows.items():
                    if y_key != row_y and abs(y_key - campaign_y) <= 30:  # 짹30px
                        if amount > 0:
                            scoped_nearby_items = self._tokens_in_cost_column(items, cost_column)
                            if not scoped_nearby_items:
                                scoped_nearby_items = self._tokens_left_of_boundary(
                                    items,
                                    boundary_hint
                                )
                            nearby_item = self.ocr_matcher.find_amount_in_row(
                                amount,
                                scoped_nearby_items if scoped_nearby_items else items,
                                tolerance=0.25
                            )
                        else:
                            nearby_item = self._find_amount_from_cost_column(items, cost_column)

                        if nearby_item:
                            distance = abs(y_key - campaign_y)
                            nearby_candidates.append((nearby_item, y_key, distance))
                
                if nearby_candidates:
                    # cleaned comment
                    amount_item, found_y, _ = min(nearby_candidates, key=lambda x: x[2])
                    print("[INFO]")
            
            if not amount_item:
                # As a last resort, draw row box to cost boundary even if numeric token was not found.
                boundary_x = int(cost_column['x_right']) if cost_column else None
                if boundary_hint is not None:
                    boundary_x = min(boundary_x, int(boundary_hint)) if boundary_x is not None else int(boundary_hint)

                row_is_paused = self._row_contains_keywords(
                    row_items, ["paused", "일시중지", "중지", "campaign paused"]
                )
                has_spend_signal = self._row_has_spend_like_number(row_items, cost_column, boundary_x)

                # Skip weak matches, but allow paused rows when amount is known.
                if amount <= 0 and not has_spend_signal:
                    print(f"    [SKIP] zero-amount row without spend-like token: {campaign_name[:40]}")
                    continue
                if amount > 0 and not has_spend_signal and not row_is_paused:
                    print(f"    [SKIP] weak row match without spend-like token: {campaign_name[:40]}")
                    continue

                if boundary_x is not None:
                    amount_item = {
                        'text': '',
                        'left': boundary_x,
                        'top': campaign_item['top'],
                        'width': 1,
                        'height': campaign_item['height']
                    }
                    print(f"    [FALLBACK] row box without explicit amount token: {campaign_name[:40]}")
            
            if not amount_item:
                print("[INFO]")
                
                # cleaned comment
                row_text = ' | '.join([item['text'] for item in row_items])
                print("[WARN] runtime message")
                
                # cleaned comment
                numbers_found = []
                for item in row_items:
                    # cleaned comment
                    comma_nums = re.findall(r'\d{1,3}(?:,\d{3})+', item['text'])
                    # cleaned comment
                    plain_nums = re.findall(r'\d{5,}', item['text'])
                    for num in comma_nums + plain_nums:
                        try:
                            value = float(num.replace(',', ''))
                            diff_pct = abs(value - amount) / amount * 100 if amount > 0 else 0
                            numbers_found.append((num, value, diff_pct))
                        except (TypeError, ValueError):
                            pass
                
                if numbers_found:
                    print("[INFO]")
                else:
                    print("[INFO]")
                
                # cleaned comment
                campaign_y = campaign_item['top']
                nearby_rows = []
                for y_key, items in rows.items():
                    if y_key != row_y and abs(y_key - campaign_y) <= 50:
                        nearby_rows.append((y_key, items))
                
                if nearby_rows:
                    print("[INFO]")
                    for ny, nitems in nearby_rows[:2]:  # up to 2 nearby rows
                        ntext = ' | '.join([item['text'] for item in nitems])
                        print(f"         y={ny}: {ntext[:100]}")
                
                # cleaned comment
                continue
            
            # cleaned comment
            matched_campaigns.append({
                'campaign_name': campaign_name,
                'amount': amount,
                'category': category,
                'campaign_item': campaign_item,
                'campaign_left': campaign_left,
                'amount_item': amount_item,
                'row_y': row_y
            })
            
            print("[INFO]")

        # De-duplicate overlaps caused by OCR variants mapping to the same row/category.
        dedup = {}
        for m in matched_campaigns:
            key = (m.get('row_y'), m.get('category'))
            prev = dedup.get(key)
            if prev is None:
                dedup[key] = m
                continue
            prev_name = str(prev.get('campaign_name', ''))
            curr_name = str(m.get('campaign_name', ''))
            prev_amount = float(prev.get('amount', 0) or 0)
            curr_amount = float(m.get('amount', 0) or 0)
            if (curr_amount, len(curr_name)) > (prev_amount, len(prev_name)):
                dedup[key] = m
        matched_campaigns = list(dedup.values())

        # If a row has both known and unknown categories, drop unknown to preserve base color semantics.
        row_known = {}
        for m in matched_campaigns:
            row_y = m.get('row_y')
            cat = str(m.get('category', '')).lower()
            if cat and cat != 'unknown':
                row_known[row_y] = True
        if row_known:
            matched_campaigns = [
                m for m in matched_campaigns
                if not (
                    str(m.get('category', '')).lower() == 'unknown'
                    and row_known.get(m.get('row_y'), False)
                )
            ]

        # Post-validation: repair right-side outliers (e.g., impressions picked as amount).
        spend_center_x = self._estimate_spend_center_x(rows, boundary_hint, cost_column)
        if matched_campaigns and spend_center_x is not None:
            repaired = 0
            right_tolerance = max(80, int(image.width * 0.055))
            for m in matched_campaigns:
                row_items = rows.get(m.get('row_y'), [])
                amount_item = m.get('amount_item')
                if not row_items or not amount_item:
                    continue

                a_left = int(amount_item.get('left', 0))
                a_right = a_left + int(amount_item.get('width', 0))
                a_center = (a_left + a_right) / 2.0

                out_of_boundary = boundary_hint is not None and a_center > float(boundary_hint) + 3.0
                right_outlier = a_center > float(spend_center_x) + float(right_tolerance)
                if not (out_of_boundary or right_outlier):
                    continue

                replacement = self._choose_amount_candidate_by_rules(
                    row_items=row_items,
                    target_amount=float(m.get('amount', 0) or 0),
                    boundary_x=boundary_hint,
                    spend_center_x=spend_center_x,
                    cost_column=cost_column,
                )
                if not replacement:
                    continue

                r_left = int(replacement.get('left', 0))
                r_right = r_left + int(replacement.get('width', 0))
                r_center = (r_left + r_right) / 2.0
                if boundary_hint is not None and r_center > float(boundary_hint) + 3.0:
                    continue

                m['amount_item'] = replacement
                repaired += 1

            if repaired > 0:
                print(f"[CHECK] repaired right-side amount outliers: {repaired}")

        print("[INFO]")
        
        # 4. Draw boxes
        overlay = image.copy()
        draw = ImageDraw.Draw(overlay, 'RGBA')
        
        # cleaned comment
        # cleaned comment
        print("[INFO]")
        
        for match in matched_campaigns:
            category = match['category']
            
            # cleaned comment
            rgba_color = self.legacy_analyzer.get_color_for_category(category)
            # cleaned comment
            outline_color = rgba_color[:3]
            
            # cleaned comment
            # cleaned comment
            
            campaign_item = match['campaign_item']
            amount_item = match['amount_item']
            row_y = match['row_y']
            
            # cleaned comment
            row_items = rows.get(row_y, [])
            if row_items:
                # cleaned comment
                row_top = min(item['top'] for item in row_items)
                row_bottom = max(item['top'] + item['height'] for item in row_items)
            else:
                # cleaned comment
                row_top = campaign_item['top']
                row_bottom = campaign_item['top'] + campaign_item['height']
            
            # cleaned comment
            padding = 5
            box_left = max(0, int(match.get('campaign_left', campaign_item['left'])) - padding)
            
            # cleaned comment
            # cleaned comment
            campaign_top = campaign_item['top']
            campaign_bottom = campaign_item['top'] + campaign_item['height']
            amount_top = amount_item['top']
            amount_bottom = amount_item['top'] + amount_item['height']
            
            # cleaned comment
            box_top = max(0, min(campaign_top, amount_top) - padding)
            box_bottom = min(image.height, max(campaign_bottom, amount_bottom) + padding)
            
            amount_right = amount_item['left'] + amount_item['width'] + padding
            if cost_column:
                # Hard cap to cost column end to avoid spilling into impressions.
                amount_right = int(cost_column['x_right']) + padding
            row_cost_extent = self._find_row_cost_extent_right(
                row_items,
                boundary_hint,
                base_item=amount_item
            )
            if row_cost_extent is not None:
                amount_right = max(amount_right, int(row_cost_extent) + padding)
            if boundary_hint is not None:
                amount_right = min(amount_right, int(boundary_hint))
            box_right = min(image.width, amount_right)
            
            # cleaned comment
            draw.rectangle(
                [box_left, box_top, box_right, box_bottom],
                fill=None,  # transparent fill
                outline=outline_color,
                width=5
            )
        
        # cleaned comment
        unique_categories = {}
        for match in matched_campaigns:
            cat = match['category']
            if cat not in unique_categories:
                rgba = self.legacy_analyzer.get_color_for_category(cat)
                unique_categories[cat] = rgba[:3]
        
        for cat in sorted(unique_categories.keys()):
            rgb = unique_categories[cat]
            color_name = f"RGB{rgb}"
            # cleaned comment
            if rgb == (255, 0, 0):
                color_name = "④컯"
            elif rgb == (0, 0, 255):
                color_name = "blue"
            elif rgb == (144, 238, 144):
                color_name = "green"
            print(f"    {cat}: {color_name}")
        
        # 5. Save output image
        output_path = os.path.join(
            self.legacy_analyzer.output_dir,
            os.path.splitext(filename)[0] + '_colored.png'
        )
        overlay.convert('RGB').save(output_path)
        print(f"[OK] Saved output: {output_path}")
        
        # cleaned comment
        for match in matched_campaigns:
            if filename not in self.legacy_analyzer.file_campaigns:
                self.legacy_analyzer.file_campaigns[filename] = []
            
            self.legacy_analyzer.file_campaigns[filename].append((
                match['campaign_name'],
                match['amount'],
                match['category'],
                match['row_y']
            ))
    
    def run(self):
        """Run analyzer for the configured input directory."""
        print("=" * 60)
        print("[INFO]")
        print("=" * 60)
        
        input_dir = self.legacy_analyzer.input_dir
        print(f"[INFO] Input dir: {input_dir}")
        
        # cleaned comment
        if not os.path.exists(input_dir):
            print("[INFO]")
            return
        
        if not os.path.isdir(input_dir):
            print("[INFO]")
            return
        
        # cleaned comment
        pdf_files = []
        image_files = []
        
        try:
            for file in os.listdir(input_dir):
                file_path = os.path.join(input_dir, file)
                if os.path.isfile(file_path):
                    ext = os.path.splitext(file)[1].lower()
                    if ext == '.pdf':
                        pdf_files.append((file_path, file))
                    elif ext in ['.png', '.jpg', '.jpeg']:
                        image_files.append((file_path, file))
        except Exception as e:
            print("[WARN] runtime message")
            import traceback
            traceback.print_exc()
            return
        
        if not pdf_files and not image_files:
            print("[INFO]")
            return
        
        # cleaned comment
        if pdf_files:
            print("[INFO]")
            for pdf_path, filename in pdf_files:
                self.legacy_analyzer.process_pdf_file(pdf_path, filename)
        
        # cleaned comment
        if image_files and self.use_ai:
            print("[INFO]")
            for image_path, filename in image_files:
                try:
                    self.process_image_with_ai(image_path, filename)
                except Exception as e:
                    print("[WARN] runtime message")
        elif image_files:
            print("[INFO]")
            for image_path, filename in image_files:
                self.legacy_analyzer.process_image_file(image_path, filename)
        
        if self.legacy_analyzer.file_campaigns:
            self.legacy_analyzer.generate_excel_report()
            print("[INFO]")


def _load_api_key_from_file_static() -> Optional[str]:
    """Load API key from local api_key.txt (fallback only)."""
    script_dir = Path(__file__).resolve().parent
    api_key_file = script_dir / 'api_key.txt'
    key = load_api_key([], fallback_file=api_key_file)
    if key:
        print("[OK] Loaded API key from api_key.txt")
    return key

def main():
    """CLI entry point."""
    import sys
    
    # cleaned comment
    api_key = load_api_key(
        ['GEMINI_API_KEY', 'GOOGLE_API_KEY'],
        fallback_file=Path(__file__).resolve().parent / 'api_key.txt'
    )
    
    if not api_key:
        print('=' * 70)
        print('[WARN] GEMINI_API_KEY is not set.')
        print('=' * 70)
        print()
        print('PowerShell:')
        print('  $env:GEMINI_API_KEY = "your-api-key-here"')
        print('  python campaign_analyzer_ai_v3_final.py')
        print()
        print('Fallback: run without AI mode.')
        print('=' * 70)
        use_ai = False
    else:
        print('[OK] Gemini API key detected')
        use_ai = True

    input_dir = sys.argv[1] if len(sys.argv) > 1 else 'input'
    
    analyzer = ImprovedHybridAnalyzer(
        input_dir=input_dir,
        use_ai=use_ai,
        api_key=api_key
    )
    analyzer.run()


if __name__ == '__main__':
    main()
