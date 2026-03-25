"""
캠페인 분석 스크립트
PDF 및 이미지에서 캠페인 정보를 추출하고, 원본 이미지에 색상 박스를 오버레이합니다.
"""

import os
import sys
import re
import shutil
import hashlib
import colorsys
import pdfplumber
from pdf2image import convert_from_path
from PIL import Image, ImageDraw, ImageFont, ImageEnhance
import pytesseract
from collections import defaultdict, OrderedDict
from typing import Dict, List, Tuple, Optional
from pathlib import Path
import pandas as pd
from runtime_utils import configure_windows_stdio

# Windows 콘솔 인코딩 설정
configure_windows_stdio()

# ============================================================================
# 설정 및 플랫폼 유틸리티 함수 (통합)
# ============================================================================

def get_config_dir() -> Path:
    """플랫폼별 설정 디렉토리 경로 반환"""
    if sys.platform == 'win32':
        config_dir = Path(os.getenv('APPDATA', '')) / 'campaign_analyzer'
    else:
        config_dir = Path.home() / '.config' / 'campaign_analyzer'
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir

def load_config(key: str, default: Optional[str] = None) -> Optional[str]:
    """설정 읽기"""
    config_file = get_config_dir() / 'config.txt'
    if not config_file.exists():
        return default
    with open(config_file, 'r', encoding='utf-8') as f:
        for line in f:
            if '=' in line:
                k, v = line.strip().split('=', 1)
                if k == key:
                    return v
    return default

def get_poppler_path() -> Optional[str]:
    """Poppler 경로 가져오기"""
    path = load_config('poppler_path')
    if path and Path(path).exists():
        return path
    local_config = Path('poppler_config.txt')
    if local_config.exists():
        with open(local_config, 'r', encoding='utf-8') as f:
            path = f.read().strip()
            if path and Path(path).exists():
                return path
    return None

def get_tesseract_path() -> Optional[str]:
    """Tesseract 경로 가져오기"""
    path = load_config('tesseract_path')
    if path and Path(path).exists():
        return path
    local_config = Path('tesseract_config.txt')
    if local_config.exists():
        with open(local_config, 'r', encoding='utf-8') as f:
            path = f.read().strip()
            if path and Path(path).exists():
                return path
    return None

def find_tesseract_platform() -> Optional[str]:
    """Tesseract 경로 찾기 (크로스 플랫폼)"""
    tesseract_cmd = shutil.which('tesseract')
    if tesseract_cmd:
        return tesseract_cmd
    # 플랫폼별 일반 경로 확인
    if sys.platform == 'win32':
        username = os.getenv('USERNAME', '')
        common_paths = [
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
            rf"C:\Users\{username}\AppData\Local\Programs\Tesseract-OCR\tesseract.exe",
        ]
    elif sys.platform == 'darwin':  # macOS
        common_paths = ['/usr/local/bin/tesseract', '/opt/homebrew/bin/tesseract', '/usr/bin/tesseract']
    else:  # Linux
        common_paths = ['/usr/bin/tesseract', '/usr/local/bin/tesseract']
    for path in common_paths:
        if Path(path).exists():
            return path
    return None

# Poppler 경로 설정
def setup_poppler_path():
    """설정 파일에서 Poppler 경로 읽기"""
    poppler_path = get_poppler_path()
    if poppler_path:
        os.environ['PATH'] = poppler_path + os.pathsep + os.environ.get('PATH', '')

setup_poppler_path()

# Tesseract 경로 설정
def find_tesseract_path():
    """Tesseract 경로 찾기 (전역 함수)"""
    return get_tesseract_path() or find_tesseract_platform()

tesseract_path = find_tesseract_path()
if tesseract_path:
    pytesseract.pytesseract.tesseract_cmd = tesseract_path


class CampaignAnalyzer:
    """캠페인 분석 클래스"""
    
    # 기본 분류별 색상 매핑 (RGBA - 투명도 포함)
    BASE_COLOR_MAP = {
        'dm': (255, 0, 0, 100),      # 빨간색 (반투명)
        'isa': (0, 0, 255, 100),     # 파란색 (반투명)
        'an': (144, 238, 144, 100),  # 연두색 (반투명)
    }
    
    # 동적으로 생성된 색상 저장
    _dynamic_colors = {}
    
    def __init__(self, input_dir: str = '.', output_dir: str = 'output'):
        """
        Args:
            input_dir: 입력 파일이 있는 디렉토리
            output_dir: 출력 파일을 저장할 디렉토리
        """
        self.input_dir = input_dir
        self.output_dir = output_dir
        self.file_campaigns = {}  # {파일명: [(campaign_name, amount, category, y_position), ...]}
        
        # 출력 디렉토리 생성
        os.makedirs(self.output_dir, exist_ok=True)
    
    @classmethod
    def get_color_for_category(cls, category: str) -> Tuple[int, int, int, int]:
        """분류에 대한 색상 반환 (기존 색상이 없으면 동적으로 생성)"""
        # 기본 색상이 있으면 사용
        if category in cls.BASE_COLOR_MAP:
            return cls.BASE_COLOR_MAP[category]
        
        # 동적 색상이 이미 생성되었으면 사용
        if category in cls._dynamic_colors:
            return cls._dynamic_colors[category]
        
        # 새로운 색상 생성 (기존 색상과 충분히 다르게)
        color = cls._generate_color_for_category(category)
        cls._dynamic_colors[category] = color
        r, g, b, a = color
        print(f"  새로운 분류 발견: '{category}' -> RGB({r}, {g}, {b})")
        return color
    
    @classmethod
    def _color_distance(cls, color1: Tuple[int, int, int], color2: Tuple[int, int, int]) -> float:
        """두 색상 간의 거리 계산 (RGB 유클리드 거리)"""
        r1, g1, b1 = color1[:3]
        r2, g2, b2 = color2[:3]
        return ((r1 - r2) ** 2 + (g1 - g2) ** 2 + (b1 - b2) ** 2) ** 0.5
    
    @classmethod
    def _hue_distance(cls, hue1: float, hue2: float) -> float:
        """두 색상 각도 간의 최소 거리 계산 (0-180도)"""
        diff = abs(hue1 - hue2)
        return min(diff, 360 - diff)
    
    @classmethod
    def _generate_color_for_category(cls, category: str) -> Tuple[int, int, int, int]:
        """카테고리명을 기반으로 고유한 색상 생성 (균등 분할된 색상환 사용)"""
        # 모든 기존 색상 수집
        all_colors = list(cls.BASE_COLOR_MAP.values()) + list(cls._dynamic_colors.values())
        existing_hues = []
        existing_rgb_colors = []
        for r, g, b, a in all_colors:
            h, s, v = colorsys.rgb_to_hsv(r/255.0, g/255.0, b/255.0)
            existing_hues.append(h * 360)
            existing_rgb_colors.append((r, g, b))
        
        # 고정 색상의 색조 영역 (각 ±40°는 피함)
        reserved_ranges = [
            (0 - 40, 0 + 40),      # 빨강 주변 (320-40°)
            (240 - 40, 240 + 40),  # 파랑 주변 (200-280°)
            (120 - 40, 120 + 40),  # 연두 주변 (80-160°)
        ]
        
        # 사용 가능한 색조 후보군 생성 (예약된 영역 제외)
        # 주황(30), 시안(180), 마젠타(300), 연보라(270), 청록(160), 황금(45) 등
        candidate_hues = []
        for h in range(0, 360, 10):  # 10도 간격으로 더 세밀하게 후보 생성
            is_reserved = False
            for start, end in reserved_ranges:
                # 순환 구조를 고려한 범위 체크
                if start < 0:
                    if h >= (360 + start) or h <= end:
                        is_reserved = True
                        break
                elif end > 360:
                    if h >= start or h <= (end - 360):
                        is_reserved = True
                        break
                else:
                    if start <= h <= end:
                        is_reserved = True
                        break
            
            if not is_reserved:
                candidate_hues.append(h)
        
        # 이미 사용된 색조와 최대한 먼 색조 선택
        if not candidate_hues:
            candidate_hues = list(range(0, 360, 10))  # 폴백
        
        # 카테고리명 해시로 일관된 시드 생성
        hash_obj = hashlib.md5(category.encode())
        hash_int = int(hash_obj.hexdigest()[:8], 16)
        
        # 기존 색조들과 최대한 먼 후보 찾기 (RGB 거리도 함께 고려)
        best_hue = None
        best_saturation = 0.8
        best_value = 0.9
        best_score = -1  # 색조 거리와 RGB 거리를 종합한 점수
        
        # 해시 기반으로 후보들을 섞어서 일관성 유지
        shuffled_candidates = sorted(candidate_hues, key=lambda h: (hash_int + h) % 360)
        
        # 채도와 명도 후보도 다양하게 생성
        saturation_candidates = [0.7, 0.75, 0.8, 0.85, 0.9, 0.95]
        value_candidates = [0.8, 0.85, 0.9, 0.95]
        
        for hue in shuffled_candidates:
            if not existing_hues:
                # 기존 색상이 없으면 해시 기반으로 선택
                best_hue = hue
                best_saturation = saturation_candidates[hash_int % len(saturation_candidates)]
                best_value = value_candidates[hash_int % len(value_candidates)]
                break
            
            # 이 색조가 기존 색조들과 얼마나 먼지 계산
            min_hue_distance = min([cls._hue_distance(hue, existing_hue) for existing_hue in existing_hues])
            
            # 각 채도/명도 조합에 대해 RGB 거리도 확인
            for sat in saturation_candidates:
                for val in value_candidates:
                    # HSV를 RGB로 변환
                    test_rgb = colorsys.hsv_to_rgb(hue / 360.0, sat, val)
                    test_r, test_g, test_b = [int(c * 255) for c in test_rgb]
                    
                    # 기존 RGB 색상들과의 최소 거리 계산
                    min_rgb_distance = min([
                        cls._color_distance((test_r, test_g, test_b), existing_rgb) 
                        for existing_rgb in existing_rgb_colors
                    ]) if existing_rgb_colors else float('inf')
                    
                    # 종합 점수 계산 (색조 거리와 RGB 거리 모두 고려)
                    # 색조 거리는 60도 이상, RGB 거리는 100 이상이면 좋은 점수
                    score = min_hue_distance * 2 + min_rgb_distance * 0.3
                    
                    # 최소 거리 기준: 색조는 60도 이상, RGB는 80 이상
                    if min_hue_distance >= 60 and min_rgb_distance >= 80:
                        if score > best_score:
                            best_score = score
                            best_hue = hue
                            best_saturation = sat
                            best_value = val
                    
                    # 더 엄격한 기준도 시도 (색조 70도, RGB 100 이상)
                    if min_hue_distance >= 70 and min_rgb_distance >= 100:
                        if score > best_score:
                            best_score = score
                            best_hue = hue
                            best_saturation = sat
                            best_value = val
            
            # 충분히 먼 색조를 찾으면 즉시 사용
            if min_hue_distance >= 60 and best_hue is not None:
                break
        
        # 최종 색조 결정 (후보를 찾지 못한 경우)
        if best_hue is None:
            # 기존 색조와 가장 먼 후보 선택
            if existing_hues:
                best_hue = max(shuffled_candidates, 
                             key=lambda h: min([cls._hue_distance(h, eh) for eh in existing_hues]))
            else:
                best_hue = shuffled_candidates[0] if shuffled_candidates else hash_int % 360
            best_saturation = saturation_candidates[hash_int % len(saturation_candidates)]
            best_value = value_candidates[hash_int % len(value_candidates)]
        
        # HSV를 RGB로 변환
        rgb = colorsys.hsv_to_rgb(best_hue / 360.0, best_saturation, best_value)
        r, g, b = [int(c * 255) for c in rgb]
        
        return (r, g, b, 100)  # 반투명
    
    @property
    def COLOR_MAP(self) -> Dict[str, Tuple[int, int, int, int]]:
        """현재 사용 중인 모든 색상 매핑 반환"""
        result = self.BASE_COLOR_MAP.copy()
        result.update(self._dynamic_colors)
        return result
    
    def pdf_to_images(self, pdf_path: str, dpi: int = 200) -> List[Image.Image]:
        """PDF 파일을 이미지로 변환"""
        try:
            # Poppler 경로 설정
            poppler_path = None
            config_file = Path("poppler_config.txt")
            if config_file.exists():
                with open(config_file, 'r', encoding='utf-8') as f:
                    poppler_path = f.read().strip()
            
            if poppler_path and Path(poppler_path).exists():
                images = convert_from_path(pdf_path, dpi=dpi, poppler_path=poppler_path)
            else:
                images = convert_from_path(pdf_path, dpi=dpi)
            return images
        except Exception as e:
            print(f"PDF 변환 오류 ({pdf_path}): {e}")
            print("  Poppler가 설치되어 있는지 확인해주세요.")
            return []
    
    def extract_text_with_positions(self, image: Image.Image) -> List[Dict]:
        """이미지에서 텍스트와 위치 정보 추출 (OCR)"""
        try:
            # pytesseract의 image_to_data 사용하여 위치 정보 포함
            data = pytesseract.image_to_data(image, lang='kor+eng', output_type=pytesseract.Output.DICT)
            
            texts = []
            n_boxes = len(data['text'])
            for i in range(n_boxes):
                if int(data['conf'][i]) > 0:  # 신뢰도가 0보다 큰 경우만
                    text = data['text'][i].strip()
                    if text:
                        texts.append({
                            'text': text,
                            'left': data['left'][i],
                            'top': data['top'][i],
                            'width': data['width'][i],
                            'height': data['height'][i],
                            'conf': data['conf'][i]
                        })
            return texts
        except Exception as e:
            print(f"OCR 오류: {e}")
            return []
    
    def extract_text_from_pdf(self, pdf_path: str) -> str:
        """PDF 파일에서 텍스트 추출"""
        text = ""
        try:
            with pdfplumber.open(pdf_path) as pdf:
                for page in pdf.pages:
                    page_text = page.extract_text()
                    if page_text:
                        text += page_text + "\n"
        except Exception as e:
            print(f"PDF 추출 오류 ({pdf_path}): {e}")
        return text
    
    def extract_campaigns_with_coords_from_pdf(self, pdf_path: str) -> Dict[int, List[Tuple[str, float, str, Dict]]]:
        """PDF에서 캠페인과 좌표 정보 추출 (페이지별)"""
        page_campaigns = {}
        
        try:
            with pdfplumber.open(pdf_path) as pdf:
                for page_num, page in enumerate(pdf.pages):
                    # 페이지 텍스트 추출
                    text = page.extract_text() or ""
                    campaigns = self.extract_campaigns_from_text(text)
                    
                    # 각 캠페인에 대한 좌표 찾기
                    campaign_coords = []
                    found_count = 0
                    failed_campaigns = []
                    
                    for campaign_name, amount in campaigns:
                        category = self.parse_campaign_name(campaign_name)
                        
                        # PDF에서 캠페인명 위치 찾기 (금액 포함)
                        # Instagram 접두사가 있는 경우 제거한 버전으로 찾기
                        search_name = campaign_name
                        if campaign_name.startswith("Instagram - "):
                            # "Instagram - fb_m_..." -> "fb_m_..."로 변환
                            search_name = campaign_name.replace("Instagram - ", "")
                            
                            # Instagram 접두사가 있는 모든 변형으로 시도
                            instagram_variants = [
                                f"Instagram - {search_name}",
                                f"Instagram- {search_name}",
                                f"instagram - {search_name}",
                                f"instagram- {search_name}",
                            ]
                            coords = None
                            for variant in instagram_variants:
                                coords = self.find_text_coords_in_pdf_page(page, variant, amount)
                                if coords:
                                    break
                        else:
                            # Facebook 캠페인은 그대로 찾기
                            coords = self.find_text_coords_in_pdf_page(page, search_name, amount)
                        
                        if coords:
                            found_count += 1
                        else:
                            failed_campaigns.append(f"{campaign_name[:35]} (금액: {amount:,.0f})")
                            # 디버깅: 실패한 캠페인 상세 정보 출력 (처음 3개만)
                            if len(failed_campaigns) <= 3:
                                print(f"      디버그: 좌표 찾기 실패 - '{campaign_name[:50]}' (금액: {amount:,.0f})")
                        
                        campaign_coords.append((campaign_name, amount, category, coords))
                    
                    if campaign_coords:
                        page_campaigns[page_num] = campaign_coords
                        print(f"    페이지 {page_num+1}: {found_count}/{len(campaign_coords)}개 캠페인 좌표 찾음")
                        if failed_campaigns and len(failed_campaigns) <= 5:
                            print(f"      좌표 찾기 실패: {', '.join(failed_campaigns)}")
                        elif failed_campaigns:
                            print(f"      좌표 찾기 실패: {len(failed_campaigns)}개 (OCR로 대체 시도)")
        except Exception as e:
            print(f"PDF 좌표 추출 오류 ({pdf_path}): {e}")
            import traceback
            traceback.print_exc()
        
        return page_campaigns
    
    def find_text_coords_in_pdf_page(self, page, search_text: str, amount: float = 0.0) -> Dict:
        """PDF 페이지에서 텍스트의 정확한 좌표 찾기 (금액 포함)"""
        # Instagram 캠페인인지 확인
        is_instagram_campaign = search_text.lower().startswith('instagram')
        
        # 캠페인명 정규화 (instagram 접두사 제거)
        search_lower = search_text.lower()
        # 여러 형식의 instagram 접두사 제거 (공백 포함 처리)
        search_lower = re.sub(r'instagram\s*[-:]?\s*', '', search_lower, flags=re.IGNORECASE)
        search_lower = search_lower.strip()
        # 하이픈으로 시작하는 경우 제거
        if search_lower.startswith('-'):
            search_lower = search_lower[1:].strip()
        
        # 캠페인명의 고유한 부분 추출 (마지막 숫자 부분 포함)
        # 예: moc_m_app_aos_isa_ua_ao-isa_kakao_2411 -> 마지막 부분이 고유함
        search_parts = search_lower.split('_')
        if len(search_parts) >= 2:
            # 마지막 2-3개 부분이 더 고유함
            unique_parts = search_parts[-3:] if len(search_parts) >= 3 else search_parts[-2:]
        else:
            unique_parts = search_parts
        
        # words를 사용하여 정확한 위치 찾기
        words = page.extract_words()
        if not words:
            return None
        
        # 같은 행(y 좌표)에 있는 단어들 그룹화 (더 정확한 그룹화)
        rows = {}
        for word in words:
            # 소수점 첫째 자리까지 반올림하여 더 정확한 그룹화
            y_key = round(word['top'], 1)
            if y_key not in rows:
                rows[y_key] = []
            rows[y_key].append(word)
        
        # 각 행에서 캠페인명 정확히 찾기
        best_score = 0
        best_row_words = None
        exact_match = False
        
        for y_key, row_words in sorted(rows.items()):
            # 행의 전체 텍스트 (Instagram 접두사 포함)
            row_text = ' '.join([w['text'].lower() for w in row_words])
            
            # Instagram 캠페인을 검색하는 경우, Instagram이 없는 행은 건너뛰기
            if is_instagram_campaign and 'instagram' not in row_text:
                continue
            
            # Facebook 캠페인을 검색하는 경우, Instagram이 있는 행은 건너뛰기  
            if not is_instagram_campaign and 'instagram' in row_text:
                continue
            
            # Instagram 접두사 제거한 버전도 준비
            row_text_cleaned = re.sub(r'instagram\s*[-:]?\s*', '', row_text, flags=re.IGNORECASE).strip()
            if row_text_cleaned.startswith('-'):
                row_text_cleaned = row_text_cleaned[1:].strip()
            
            # 완전 일치 확인 (원본 및 정리된 버전 모두 확인)
            # 공백을 언더바로 변환한 버전도 확인 (PDF에서 공백이 언더바로 표시될 수 있음)
            row_text_no_space = row_text.replace(' ', '_')
            row_text_cleaned_no_space = row_text_cleaned.replace(' ', '_')
            search_lower_no_space = search_lower.replace(' ', '_')
            
            # Instagram 접두사가 있는 경우 원본 텍스트도 확인
            search_with_instagram = f"instagram {search_lower}" if not search_lower.startswith('instagram') else search_lower
            
            if (search_lower in row_text or 
                search_lower in row_text_cleaned or
                search_lower_no_space in row_text_no_space or
                search_lower_no_space in row_text_cleaned_no_space or
                search_with_instagram in row_text):
                best_row_words = row_words
                exact_match = True
                break
            
            # 고유한 부분 매칭 점수 계산 (개선된 알고리즘)
            score = 0
            matched_unique = 0
            total_chars_matched = 0
            
            for part in unique_parts:
                if len(part) >= 2:
                    # 정확한 부분 일치 (높은 점수) - 원본 및 정리된 버전 모두 확인
                    if part in row_text or part in row_text_cleaned:
                        score += len(part) * 15
                        matched_unique += 1
                        total_chars_matched += len(part)
                    # 하이픈 제거 후 일치
                    elif (part.replace('-', '') in row_text.replace('-', '') or 
                          part.replace('-', '') in row_text_cleaned.replace('-', '')):
                        score += len(part) * 8
                        matched_unique += 1
                        total_chars_matched += len(part)
                    # 부분 문자열 일치 (낮은 점수) - 각 단어에서도 확인
                    elif any(part in w['text'].lower() for w in row_words):
                        score += len(part) * 3
                        total_chars_matched += len(part) // 2
                    # Instagram 접두사가 있는 경우에도 매칭 시도
                    elif 'instagram' in row_text and part in row_text_cleaned:
                        score += len(part) * 12  # 중간 점수
                        matched_unique += 1
                        total_chars_matched += len(part)
            
            # 고유한 부분이 대부분 일치하면 보너스 점수
            if len(unique_parts) > 0:
                match_ratio = matched_unique / len(unique_parts)
                if match_ratio >= 0.8:
                    score += 50  # 높은 보너스
                elif match_ratio >= 0.6:
                    score += 30  # 중간 보너스
                elif match_ratio >= 0.4:
                    score += 15  # 낮은 보너스
            
            # 전체 텍스트 길이 대비 매칭된 문자 비율 고려
            if len(search_lower) > 0:
                char_match_ratio = total_chars_matched / len(search_lower)
                score += int(char_match_ratio * 20)
            
            if score > best_score:
                best_score = score
                best_row_words = row_words
        
        # 동적 점수 기준 (캠페인명 길이에 따라 조정)
        # Instagram 접두사가 있는 경우 점수 기준을 낮춤
        min_score = max(10, len(search_lower) * 1.0)  # 기준 더 완화
        if best_row_words is None:
            return None
        
        if not exact_match and best_score < min_score:
            # 점수가 낮아도 고유한 부분이 일부라도 매칭되면 시도
            if best_score >= 10:  # 최소 점수 기준 더 완화
                pass  # 계속 진행
            else:
                # 디버깅: 실패한 경우 정보 출력
                if best_score > 0:
                    print(f"      경고: 점수 부족 ({best_score:.0f} < {min_score:.0f}) - {search_text[:40]}...")
                return None
        
        # 캠페인명이 있는 행의 좌표 계산
        x0 = min(w['x0'] for w in best_row_words)
        top = min(w['top'] for w in best_row_words)
        x1 = max(w['x1'] for w in best_row_words)
        bottom = max(w['bottom'] for w in best_row_words)
        
        # 금액이 있으면 같은 행 또는 인접한 행에서 금액 찾기
        if amount > 0:
            # 금액을 여러 형식으로 변환 (정수, 콤마 포함 등)
            amount_int = int(amount)
            amount_float = amount
            amount_str = str(amount_int)
            amount_str_no_comma = amount_str.replace(',', '')
            
            # 금액 패턴 (콤마 포함 가능, 작은 금액도 포함)
            amount_patterns = [
                amount_str_no_comma,  # 기본 형식
                f"{amount_int:,}",  # 콤마 포함
                str(amount_int)[:-3] if len(str(amount_int)) > 3 else str(amount_int),  # 일부만 매칭
            ]
            
            # 작은 금액의 경우 정확한 숫자도 추가
            if amount < 1000:
                amount_patterns.append(str(amount_int))
                # 소수점이 있는 경우도 추가
                if amount != amount_int:
                    amount_patterns.append(f"{amount:.2f}".rstrip('0').rstrip('.'))
            
            # 매우 작은 금액(100 미만)의 경우 더 많은 패턴 추가
            if amount < 100:
                amount_patterns.extend([
                    f"{amount_int:02d}",  # 2자리 형식
                    f"{amount_int:03d}",  # 3자리 형식
                ])
            
            # 같은 행에서 금액 찾기
            found_amount = False
            for word in best_row_words:
                word_text_original = word['text']
                # 금액 단위 제거 (₩, 원, $, 콤마, 공백 등)
                word_text_cleaned = word_text_original.replace('₩', '').replace('원', '').replace('$', '').replace(',', '').replace(' ', '').replace('.', '')
                
                # 금액 패턴 중 하나와 일치하는지 확인
                for pattern in amount_patterns:
                    pattern_clean = pattern.replace(',', '').replace('.', '')
                    # 패턴이 단어에 포함되거나, 단어가 패턴에 포함되는지 확인
                    if pattern_clean in word_text_cleaned or word_text_cleaned in pattern_clean:
                        # 금액이 같은 행에 있으면 박스 확장
                        x1 = max(x1, word['x1'])
                        found_amount = True
                        break
                    # 원본 텍스트에서도 확인 (콤마, 소수점 포함)
                    word_text_no_unit = word_text_original.replace('₩', '').replace('원', '').replace('$', '')
                    if pattern in word_text_no_unit or word_text_no_unit.replace(',', '') == pattern.replace(',', ''):
                        x1 = max(x1, word['x1'])
                        found_amount = True
                        break
                if found_amount:
                    break
                
                # 숫자로 직접 비교 (작은 금액은 정확히, 큰 금액은 오차 10% 이내)
                try:
                    # 여러 형식 시도 - 금액 단위 제거 후 숫자 추출
                    word_num_str = word_text_cleaned
                    # 숫자만 추출 (앞뒤 문자 제거)
                    numbers_only = re.findall(r'\d+', word_num_str)
                    if numbers_only:
                        # 가장 긴 숫자 사용 (금액일 가능성이 높음)
                        word_num_str = max(numbers_only, key=len)
                    
                    word_num = float(word_num_str)
                    if amount < 100:
                        # 작은 금액은 정확히 일치해야 함 (오차 1 이내)
                        if abs(word_num - amount) < 1:
                            x1 = max(x1, word['x1'])
                            found_amount = True
                            break
                    else:
                        # 큰 금액은 오차 10% 이내
                        if abs(word_num - amount) < amount * 0.1:
                            x1 = max(x1, word['x1'])
                            found_amount = True
                            break
                except (ValueError, TypeError):
                    # 숫자가 아닌 경우 건너뛰기
                    pass
            
            # 같은 행에 없으면 인접한 행에서 찾기 (위아래 20포인트 이내로 확대)
            if not found_amount:
                campaign_y = round(top, 1)
                best_amount_match = None
                best_amount_distance = float('inf')
                best_amount_coords = None
                
                for y_key, row_words in rows.items():
                    # 인접한 행인지 확인 (y 좌표 차이가 20 이하로 확대)
                    if abs(y_key - campaign_y) <= 20:
                        for word in row_words:
                            word_text_original = word['text']
                            # 금액 단위 제거
                            word_text_cleaned = word_text_original.replace('₩', '').replace('￦', '').replace('원', '').replace('$', '').replace(',', '').replace(' ', '').replace('.', '')
                            
                            # 숫자로 직접 비교 (가장 가까운 금액 찾기)
                            try:
                                # 숫자만 추출
                                numbers_only = re.findall(r'\d+', word_text_cleaned)
                                if numbers_only:
                                    word_num_str = max(numbers_only, key=len)
                                    word_num = float(word_num_str)
                                    
                                    # 금액과의 차이 계산
                                    if amount < 100:
                                        # 작은 금액은 정확히 일치해야 함
                                        distance = abs(word_num - amount)
                                        if distance < 1 and distance < best_amount_distance:
                                            best_amount_distance = distance
                                            best_amount_match = word
                                            best_amount_coords = (y_key, row_words)
                                    else:
                                        # 큰 금액은 오차 10% 이내에서 가장 가까운 것
                                        distance = abs(word_num - amount)
                                        if distance < amount * 0.1 and distance < best_amount_distance:
                                            best_amount_distance = distance
                                            best_amount_match = word
                                            best_amount_coords = (y_key, row_words)
                            except (ValueError, TypeError):
                                pass
                
                # 가장 가까운 금액이 발견되면 적용
                if best_amount_match:
                    y_key, row_words = best_amount_coords
                    x1 = max(x1, best_amount_match['x1'])
                    top = min(top, min(w['top'] for w in row_words))
                    bottom = max(bottom, max(w['bottom'] for w in row_words))
                    found_amount = True
        
        return {
            'x0': x0,
            'top': top,  # 페이지 상단에서의 거리
            'x1': x1,
            'bottom': bottom,  # 페이지 상단에서의 거리 (top보다 큼)
            'page_width': page.width,
            'page_height': page.height
        }
    
    def parse_campaign_name(self, campaign_name: str) -> str:
        """
        캠페인명에서 네 번째 언더바 뒤의 파라미터 추출
        예: moc_m_app_aos_isa_ua_ao-isa_kakao_2411 -> isa
        예: fb_m_app_aos_gb_ua_it_non_2506 -> gb
        예: instagram-moc_m_app_aos_isa_ua_ao-isa_kakao_2411 -> isa
        """
        # "Instagram - " 또는 "instagram-" 같은 접두사 제거
        campaign_name = campaign_name.lower()
        campaign_name = campaign_name.replace('instagram - ', '').replace('instagram:', '').replace('instagram-', '').strip()
        
        # 하이픈으로 시작하는 경우 제거 (예: "-moc_m_app..." -> "moc_m_app...")
        if campaign_name.startswith('-'):
            campaign_name = campaign_name[1:].strip()
        
        parts = campaign_name.split('_')
        if len(parts) >= 5:
            # 네 번째 언더바 뒤 = 인덱스 4 (0-based)
            return parts[4]
        elif len(parts) >= 4:
            return parts[3]
        return "unknown"
    
    def extract_amount_from_text(self, text: str) -> float:
        """텍스트에서 금액 추출"""
        # 1순위: ￦ 기호 바로 뒤의 숫자 (가장 확실한 금액)
        won_patterns = [
            r'￦\s*(\d{1,3}(?:,\d{3})+(?:\.\d+)?)',  # ￦ 뒤의 콤마가 있는 숫자
            r'￦\s*(\d+(?:\.\d+)?)',  # ￦ 뒤의 모든 숫자
            r'₩\s*(\d{1,3}(?:,\d{3})+(?:\.\d+)?)',  # ₩ 뒤의 콤마가 있는 숫자
            r'₩\s*(\d+(?:\.\d+)?)',  # ₩ 뒤의 모든 숫자
        ]
        
        # 원화 기호가 있는 금액들을 모두 수집 (가장 큰 금액 선택)
        won_amounts = []
        for pattern in won_patterns:
            matches = re.findall(pattern, text)
            for match in matches:
                try:
                    amount = float(match.replace(',', ''))
                    if amount > 0:
                        won_amounts.append(amount)
                except ValueError:
                    continue
        
        # 원화 기호가 있는 금액이 있으면 가장 큰 금액 반환
        if won_amounts:
            return max(won_amounts)
        
        # 2순위: 콤마가 있는 큰 숫자 (공백 제거하지 않고 직접 매칭)
        # 콤마가 있는 숫자 패턴 (예: 1,713,510)
        comma_pattern = r'\b(\d{1,3}(?:,\d{3}){1,}(?:\.\d+)?)\b'
        comma_matches = re.findall(comma_pattern, text)
        comma_amounts = []
        for match in comma_matches:
            try:
                amount = float(match.replace(',', ''))
                # 연도 제외 (1900-2100 범위)
                if 1900 <= amount <= 2100:
                    continue
                if amount > 0:
                    comma_amounts.append(amount)
            except ValueError:
                continue
        
        # 콤마가 있는 금액이 있으면 가장 큰 금액 반환
        if comma_amounts:
            return max(comma_amounts)
        
        # 3순위: 일반 금액 패턴 (원화 기호가 없는 경우, 공백 제거하지 않음)
        # 단위 제거하되 공백은 유지
        text_no_units = text.replace('₩', '').replace('￦', '').replace('원', '').replace('$', '')
        
        # 5자리 이상 숫자 (콤마 없이도 큰 금액일 가능성)
        large_number_pattern = r'\b(\d{5,})\b'
        large_matches = re.findall(large_number_pattern, text_no_units)
        large_amounts = []
        for match in large_matches:
            try:
                amount = float(match)
                # 연도 제외 (1900-2100 범위)
                if 1900 <= amount <= 2100:
                    continue
                if amount > 0:
                    large_amounts.append(amount)
            except ValueError:
                continue
        
        # 큰 숫자가 있으면 가장 큰 금액 반환
        if large_amounts:
            return max(large_amounts)
        
        return 0.0
    
    def find_campaign_in_text_data(self, text_data: List[Dict], campaign_name: str) -> Optional[Dict]:
        """텍스트 데이터에서 캠페인명 찾기"""
        campaign_lower = campaign_name.lower()
        
        # 여러 단어로 나누어서 찾기
        for item in text_data:
            text_lower = item['text'].lower()
            if campaign_lower in text_lower or text_lower in campaign_lower:
                return item
        
        # 부분 매칭 시도
        campaign_parts = campaign_lower.split('_')
        for item in text_data:
            text_lower = item['text'].lower()
            # 주요 부분이 일치하는지 확인
            if len(campaign_parts) >= 3:
                if campaign_parts[-1] in text_lower or campaign_parts[-2] in text_lower:
                    return item
        
        return None
    
    def extract_campaigns_from_text(self, text: str) -> List[Tuple[str, float]]:
        """텍스트에서 캠페인명과 금액 추출"""
        campaigns = []
        
        # 캠페인명 패턴 (더 유연하게, Instagram 접두사 포함 가능)
        # Instagram 접두사는 선택적이고, 실제 캠페인명만 캡처
        campaign_pattern = r'(?:instagram\s*[-:]?\s*)?([a-z0-9_-]+(?:_\d{4})?)'
        
        lines = text.split('\n')
        
        for i, line in enumerate(lines):
            line_lower = line.lower().strip()
            if not line_lower:
                continue
            
            # 라인 번호 제거 (예: "8 Instagram - ..." -> "Instagram - ...")
            line_lower = re.sub(r'^\d+\s+', '', line_lower)
            
            # Instagram 접두사가 있는지 확인하고 캠페인명 추출
            # 방법 1: Instagram 접두사 제거 후 찾기
            line_cleaned = line_lower
            line_cleaned = re.sub(r'instagram\s*[-:]?\s*', '', line_cleaned, flags=re.IGNORECASE)
            line_cleaned = line_cleaned.strip()
            
            # 하이픈으로 시작하는 경우 제거
            if line_cleaned.startswith('-'):
                line_cleaned = line_cleaned[1:].strip()
            
            # 캠페인명 찾기
            campaign_matches = re.findall(campaign_pattern, line_lower)
            found_campaign = None
            
            # 방법 1: 정규식으로 찾기 (Instagram 접두사 포함)
            for match in campaign_matches:
                # 정규식 그룹 결과 처리
                if isinstance(match, tuple):
                    # 그룹에서 실제 캠페인명 추출
                    match = match[0] if match[0] else (match[1] if len(match) > 1 and match[1] else '')
                if not match:
                    continue
                if match.count('_') >= 3 and len(match) > 10:
                    found_campaign = match.strip()
                    break
            
            # 방법 2: 정리된 라인에서 찾기
            if not found_campaign:
                campaign_matches = re.findall(r'[a-z0-9_-]+(?:_\d{4})?', line_cleaned)
                for match in campaign_matches:
                    if match.count('_') >= 3 and len(match) > 10:
                        found_campaign = match.strip()
                        break
            
            # 방법 3: 원본 라인에서 직접 찾기 (Instagram 접두사가 있어도)
            if not found_campaign:
                # Instagram 접두사를 무시하고 캠페인명 패턴 찾기
                direct_matches = re.findall(r'[a-z0-9_-]+(?:_\d{4})?', line_lower)
                for match in direct_matches:
                    # Instagram 단어 자체는 제외
                    if match.lower() in ['instagram', 'insta']:
                        continue
                    if match.count('_') >= 3 and len(match) > 10:
                        found_campaign = match.strip()
                        break
            
            # 방법 4: Instagram 접두사가 있는 경우 원본 라인에서 직접 추출
            if not found_campaign and 'instagram' in line_lower:
                # "instagram - " 또는 "instagram-" 뒤의 텍스트 찾기
                instagram_match = re.search(r'instagram\s*[-:]?\s*([a-z0-9_-]+(?:_\d{4})?)', line_lower, re.IGNORECASE)
                if instagram_match:
                    potential_campaign = instagram_match.group(1)
                    if potential_campaign.count('_') >= 3 and len(potential_campaign) > 10:
                        found_campaign = potential_campaign.strip()
            
            if found_campaign:
                # Instagram인지 Facebook인지 구분
                is_instagram = 'instagram' in line_lower
                
                # Instagram 캠페인은 접두사 추가하여 구분
                if is_instagram:
                    campaign_key = f"Instagram - {found_campaign}"
                else:
                    campaign_key = found_campaign
                
                # 같은 줄에서 금액 찾기 (캠페인명 뒤의 텍스트에서만)
                # 원본 라인에서 캠페인명 위치 찾기
                campaign_pos = -1
                if is_instagram:
                    # Instagram 접두사 포함 검색
                    instagram_prefixes = ['instagram - ', 'instagram- ', 'instagram: ']
                    for prefix in instagram_prefixes:
                        pos = line_lower.find(prefix + found_campaign.lower())
                        if pos != -1:
                            campaign_pos = pos + len(prefix) + len(found_campaign)
                            break
                    if campaign_pos == -1:
                        # Instagram 접두사 없이 검색
                        pos = line_lower.find(found_campaign.lower())
                        if pos != -1:
                            campaign_pos = pos + len(found_campaign)
                else:
                    pos = line_lower.find(found_campaign.lower())
                    if pos != -1:
                        campaign_pos = pos + len(found_campaign)
                
                # 캠페인명 뒤의 텍스트에서만 금액 추출
                if campaign_pos > 0:
                    text_after_campaign = line[campaign_pos:]
                    amount = self.extract_amount_from_text(text_after_campaign)
                else:
                    # 캠페인명 위치를 찾지 못한 경우 전체 라인에서 추출
                    amount = self.extract_amount_from_text(line)
                
                if amount > 0:
                    campaigns.append((campaign_key, amount))
                else:
                    # 다음 줄에서 금액 찾기 (다음 캠페인명이 나오기 전까지만)
                    amount = None
                    for j in range(i+1, min(i+4, len(lines))):
                        # 다음 줄에 다른 캠페인명이 있는지 확인
                        next_line_lower = lines[j].lower().strip()
                        next_line_lower = re.sub(r'^\d+\s+', '', next_line_lower)
                        next_line_cleaned = re.sub(r'instagram\s*[-:]?\s*', '', next_line_lower, flags=re.IGNORECASE).strip()
                        if next_line_cleaned.startswith('-'):
                            next_line_cleaned = next_line_cleaned[1:].strip()
                        
                        # 다음 줄에 다른 캠페인명이 있는지 확인
                        has_other_campaign = False
                        next_campaign_matches = re.findall(r'[a-z0-9_-]+(?:_\d{4})?', next_line_cleaned)
                        for next_match in next_campaign_matches:
                            if next_match.count('_') >= 3 and len(next_match) > 10:
                                # 같은 캠페인명이 아니면 다른 캠페인으로 간주
                                if next_match.lower() != found_campaign.lower():
                                    has_other_campaign = True
                                    break
                        
                        # 다른 캠페인명이 있으면 중단
                        if has_other_campaign:
                            break
                        
                        # 금액 추출 시도
                        next_amount = self.extract_amount_from_text(lines[j])
                        if next_amount > 0:
                            amount = next_amount
                            break
                    
                    if amount and amount > 0:
                        campaigns.append((campaign_key, amount))
        
        # 중복 제거 (같은 캠페인명이 여러 번 나온 경우 첫 번째 금액 사용)
        seen = {}
        unique_campaigns = []
        for campaign_name, amount in campaigns:
            if campaign_name not in seen:
                seen[campaign_name] = amount
                unique_campaigns.append((campaign_name, amount))
        
        return unique_campaigns
    
    def overlay_color_boxes_on_image(self, image: Image.Image, campaigns: List[Tuple], pdf_coords: Optional[Dict] = None) -> Image.Image:
        """이미지에 색상 박스 오버레이"""
        # 이미지를 RGBA로 변환
        if image.mode != 'RGBA':
            overlay = image.convert('RGBA')
        else:
            overlay = image.copy()
        
        draw = ImageDraw.Draw(overlay, 'RGBA')
        
        # PDF 좌표가 있으면 사용 (더 정확함)
        if pdf_coords and campaigns:
            page_width_pt = pdf_coords.get('page_width', image.width)  # PDF 포인트 단위
            page_height_pt = pdf_coords.get('page_height', image.height)  # PDF 포인트 단위
            dpi = pdf_coords.get('dpi', 200)
            
            # PDF 포인트를 픽셀로 변환 (1 포인트 = 1/72 인치)
            # DPI가 200이면: 1 포인트 = 200/72 픽셀 ≈ 2.778 픽셀
            points_to_pixels = dpi / 72.0
            
            # PDF 페이지 크기를 픽셀로 변환
            page_width_px = page_width_pt * points_to_pixels
            page_height_px = page_height_pt * points_to_pixels
            
            # 실제 이미지 크기와 변환된 PDF 크기의 비율 (이미지가 잘리거나 여백이 있을 수 있음)
            scale_x = image.width / page_width_px if page_width_px > 0 else 1
            scale_y = image.height / page_height_px if page_height_px > 0 else 1
            
            # 스케일 값 검증 및 경고
            if abs(scale_x - 1.0) > 0.1 or abs(scale_y - 1.0) > 0.1:
                print(f"      경고: 스케일 값이 비정상적입니다. scale_x={scale_x:.3f}, scale_y={scale_y:.3f}")
                print(f"        PDF 크기(픽셀): {page_width_px:.1f} x {page_height_px:.1f}")
                print(f"        이미지 크기: {image.width} x {image.height}")
            
            boxes_drawn = 0
            boxes_failed = 0
            ocr_fallback_count = 0
            
            # 좌표를 찾지 못한 캠페인을 위한 OCR 데이터 준비
            original_image = image.copy()
            text_data = None
            
            for campaign_name, amount, category, coords in campaigns:
                base_color = self.get_color_for_category(category)
                outline_color = base_color[:3]  # RGB만 사용
                fill_color = base_color  # RGBA
                
                box_drawn = False
                
                # PDF 좌표가 있는 경우
                if isinstance(coords, dict) and coords and 'top' in coords:
                    try:
                        # PDF 좌표 가져오기 (pdfplumber 형식: 포인트 단위)
                        pdf_top_pt = coords.get('top', 0)
                        pdf_bottom_pt = coords.get('bottom', pdf_top_pt + 10)
                        pdf_x0_pt = coords.get('x0', 0)
                        pdf_x1_pt = coords.get('x1', page_width_pt)
                        
                        # 포인트를 픽셀로 변환
                        pdf_top_px = pdf_top_pt * points_to_pixels
                        pdf_bottom_px = pdf_bottom_pt * points_to_pixels
                        pdf_x0_px = pdf_x0_pt * points_to_pixels
                        pdf_x1_px = pdf_x1_pt * points_to_pixels
                        
                        # 이미지 크기에 맞게 스케일링
                        box_left = int(pdf_x0_px * scale_x)
                        box_top = int(pdf_top_px * scale_y)
                        box_right = int(pdf_x1_px * scale_x)
                        box_bottom = int(pdf_bottom_px * scale_y)
                        
                        # 좌표 유효성 검증
                        if (0 <= box_left < image.width and 0 <= box_right <= image.width and
                            0 <= box_top < image.height and 0 <= box_bottom <= image.height and
                            box_left < box_right and box_top < box_bottom):
                            
                            # 박스 크기 확장 (약간의 여백)
                            padding = 3
                            box_left = max(0, box_left - padding)
                            box_top = max(0, box_top - padding)
                            box_right = min(image.width, box_right + padding)
                            box_bottom = min(image.height, box_bottom + padding)
                            
                            # 박스 높이가 너무 작으면 최소 높이 보장
                            if box_bottom - box_top < 8:
                                center_y = (box_top + box_bottom) // 2
                                box_top = max(0, center_y - 4)
                                box_bottom = min(image.height, center_y + 4)
                            
                            # 테두리 박스 그리기
                            draw.rectangle(
                                [box_left, box_top, box_right, box_bottom],
                                outline=outline_color,
                                width=5  # 테두리 두께
                            )
                            box_drawn = True
                            boxes_drawn += 1
                            
                            # 디버깅: 처음 몇 개 박스만 상세 출력
                            if boxes_drawn <= 3:
                                print(f"      박스 {boxes_drawn}: {campaign_name[:40]}...")
                                print(f"        PDF 좌표(포인트): x=[{pdf_x0_pt:.1f}, {pdf_x1_pt:.1f}], y=[{pdf_top_pt:.1f}, {pdf_bottom_pt:.1f}]")
                                print(f"        이미지 좌표: x=[{box_left}, {box_right}], y=[{box_top}, {box_bottom}]")
                        else:
                            print(f"      경고: 좌표가 이미지 범위를 벗어남 - {campaign_name[:40]}...")
                            print(f"        계산된 좌표: x=[{box_left}, {box_right}], y=[{box_top}, {box_bottom}]")
                            print(f"        이미지 크기: {image.width} x {image.height}")
                    except Exception as e:
                        print(f"      오류: 좌표 변환 실패 - {campaign_name[:40]}... ({e})")
                
                # PDF 좌표를 찾지 못했거나 유효하지 않은 경우 OCR로 대체
                if not box_drawn:
                    if text_data is None:
                        text_data = self.extract_text_with_positions(original_image)
                    
                    campaign_item = self.find_campaign_in_text_data(text_data, campaign_name)
                    
                    if campaign_item:
                        # OCR로 찾은 위치에 박스 그리기
                        left = campaign_item['left']
                        top = campaign_item['top']
                        width = campaign_item['width']
                        height = campaign_item['height']
                        
                        padding = 5
                        box_left = max(0, left - padding)
                        box_top = max(0, top - padding)
                        box_right = min(image.width, left + width + padding)
                        box_bottom = min(image.height, top + height + padding * 2)
                        
                        # 전체 행 너비로 확장
                        box_left = 0
                        box_right = image.width
                        
                        # 반투명 박스 그리기
                        draw.rectangle(
                            [box_left, box_top, box_right, box_bottom],
                            fill=fill_color,
                            outline=outline_color,
                            width=2
                        )
                        box_drawn = True
                        boxes_drawn += 1
                        ocr_fallback_count += 1
                        
                        if ocr_fallback_count <= 3:
                            print(f"      OCR 대체: {campaign_name[:40]}...")
                    else:
                        boxes_failed += 1
                        if boxes_failed <= 3:
                            print(f"      실패: 캠페인 위치를 찾을 수 없음 - {campaign_name[:40]}...")
            
            # 결과 요약 출력
            print(f"    박스 그리기 완료: {boxes_drawn}개 성공")
            if ocr_fallback_count > 0:
                print(f"      (OCR 대체: {ocr_fallback_count}개)")
            if boxes_failed > 0:
                print(f"      (실패: {boxes_failed}개)")
            
            return overlay.convert('RGB')
        
        # PDF 좌표가 없으면 OCR 사용
        original_image = image
        text_data = self.extract_text_with_positions(original_image)
        
        # 캠페인별로 박스 그리기
        for campaign_data in campaigns:
            if len(campaign_data) == 4:
                campaign_name, amount, category, y_pos = campaign_data
            else:
                continue
                
            color = self.get_color_for_category(category)
            
            # 캠페인명 위치 찾기
            campaign_item = self.find_campaign_in_text_data(text_data, campaign_name)
            
            if campaign_item:
                # 찾은 위치에 박스 그리기
                left = campaign_item['left']
                top = campaign_item['top']
                width = campaign_item['width']
                height = campaign_item['height']
                
                # 박스 크기 확장 (약간 더 크게)
                padding = 5
                box_left = max(0, left - padding)
                box_top = max(0, top - padding)
                box_right = min(image.width, left + width + padding)
                box_bottom = min(image.height, top + height + padding * 2)
                
                # 반투명 박스 그리기 (전체 행)
                box_left = 0
                box_right = image.width
                
                # 테두리 색상 (불투명하게)
                outline_color = color[:3]  # RGB만 사용 (투명도 제외)
                
                draw.rectangle([box_left, box_top, box_right, box_bottom], 
                            fill=color, outline=outline_color, width=5)
            else:
                # 위치를 찾지 못한 경우 y_pos 기반으로 그리기
                if y_pos > 0 and y_pos < image.height:
                    box_height = 30
                    box_left = 0
                    box_top = max(0, y_pos - box_height // 2)
                    box_right = image.width
                    box_bottom = min(image.height, y_pos + box_height // 2)
                    
                    # 테두리 색상
                    outline_color = color[:3]  # RGB만 사용
                    
                    draw.rectangle([box_left, box_top, box_right, box_bottom], 
                                fill=color, outline=outline_color, width=5)
        
        # RGB로 변환하여 반환
        return overlay.convert('RGB')
    
    def process_image_file(self, image_path: str, filename: str):
        """이미지 파일 처리"""
        print(f"이미지 처리 중: {filename}")
        
        image = Image.open(image_path)
        # 원본 이미지 백업 (OCR용)
        original_image = image.copy()
        
        # OCR로 텍스트 추출 (원본 이미지 사용)
        text = ""
        try:
            text = pytesseract.image_to_string(original_image, lang='kor+eng')
        except Exception as e:
            # Tesseract 경로 재시도
            tesseract_path = find_tesseract_path()
            if tesseract_path:
                pytesseract.pytesseract.tesseract_cmd = tesseract_path
                try:
                    text = pytesseract.image_to_string(original_image, lang='kor+eng')
                except (RuntimeError, OSError, ValueError):
                    print(f"  경고: 이미지 OCR 실패 (Tesseract 필요)")
                    text = ""
            else:
                print(f"  경고: Tesseract가 설치되지 않아 이미지 OCR을 건너뜁니다.")
                text = ""
        
        # 캠페인 추출
        campaigns = self.extract_campaigns_from_text(text)
        
        # 분류 및 위치 정보 추가
        categorized_campaigns = []
        text_data = self.extract_text_with_positions(original_image)
        
        for campaign_name, amount in campaigns:
            category = self.parse_campaign_name(campaign_name)
            
            # 위치 찾기
            campaign_item = self.find_campaign_in_text_data(text_data, campaign_name)
            y_pos = campaign_item['top'] if campaign_item else 0
            
            categorized_campaigns.append((campaign_name, amount, category, y_pos))
        
        # y_pos 기준으로 정렬 (원본 순서 유지)
        categorized_campaigns.sort(key=lambda x: x[3])
        
        # 파일별 저장
        self.file_campaigns[filename] = categorized_campaigns
        
        # 색상 박스 오버레이 (원본 이미지 사용)
        overlay_image = self.overlay_color_boxes_on_image(original_image, categorized_campaigns)
        
        # 결과 이미지 저장
        output_filename = os.path.splitext(filename)[0] + '_colored.png'
        output_path = os.path.join(self.output_dir, output_filename)
        overlay_image.save(output_path)
        print(f"  저장됨: {output_path}")
    
    def process_pdf_file(self, pdf_path: str, filename: str):
        """PDF 파일 처리"""
        print(f"PDF 처리 중: {filename}")
        
        # PDF에서 캠페인과 좌표 정보 추출 (페이지별)
        page_campaigns = self.extract_campaigns_with_coords_from_pdf(pdf_path)
        
        # 전체 캠페인 목록 저장 (엑셀 리포트용)
        all_campaigns = []
        for page_num, campaigns in page_campaigns.items():
            for campaign_name, amount, category, coords in campaigns:
                all_campaigns.append((campaign_name, amount, category, 0))
        
        if all_campaigns:
            print(f"  텍스트 추출로 {len(all_campaigns)}개 캠페인 발견")
            self.file_campaigns[filename] = all_campaigns
        
        # PDF를 이미지로 변환 (색상 박스 오버레이용) - DPI 고정
        dpi = 200
        images = self.pdf_to_images(pdf_path, dpi=dpi)
        
        if not images:
            if not all_campaigns:
                print("  경고: PDF에서 캠페인을 찾을 수 없습니다.")
            return
        
        # PDF 페이지 정보 가져오기 (좌표 변환용)
        try:
            with pdfplumber.open(pdf_path) as pdf:
                pdf_pages = pdf.pages
        except Exception:
            pdf_pages = []
        
        # 각 페이지에 색상 박스 오버레이
        for page_num, image in enumerate(images):
            original_image = image.copy()
            
            # 현재 페이지의 캠페인 가져오기
            if page_num in page_campaigns:
                page_campaign_list = page_campaigns[page_num]
                
                # PDF 페이지 정보
                pdf_coords = None
                if page_num < len(pdf_pages):
                    page = pdf_pages[page_num]
                    # PDF 포인트를 픽셀로 변환 (72 DPI 기준)
                    # 실제 이미지는 200 DPI로 변환되었으므로 스케일 조정
                    pdf_coords = {
                        'page_width': page.width,
                        'page_height': page.height,
                        'dpi': dpi,
                        'pdf_dpi': 72  # PDF 기본 DPI
                    }
                
                # 색상 박스 오버레이
                overlay_image = self.overlay_color_boxes_on_image(
                    original_image, 
                    page_campaign_list,
                    pdf_coords
                )
            else:
                # 캠페인이 없는 페이지는 그대로 저장
                overlay_image = original_image
            
            # 결과 이미지 저장
            if len(images) > 1:
                output_filename = os.path.splitext(filename)[0] + f'_page{page_num+1}_colored.png'
            else:
                output_filename = os.path.splitext(filename)[0] + '_colored.png'
            output_path = os.path.join(self.output_dir, output_filename)
            overlay_image.save(output_path)
            print(f"  페이지 {page_num+1} 저장됨: {output_path}")
    
    def process_files(self):
        """모든 파일 처리"""
        try:
            files = os.listdir(self.input_dir)
        except Exception as e:
            print(f"디렉토리 읽기 오류: {e}")
            return
        
        # PDF 파일 처리
        pdf_files = [f for f in files 
                     if f.lower().endswith('.pdf')]
        
        if pdf_files:
            print(f"\nPDF 파일 {len(pdf_files)}개 발견")
            for pdf_file in pdf_files:
                pdf_path = os.path.join(self.input_dir, pdf_file)
                try:
                    self.process_pdf_file(pdf_path, pdf_file)
                except Exception as e:
                    print(f"  PDF 처리 오류 ({pdf_file}): {e}")
        
        # 이미지 파일 처리
        image_extensions = ['.png', '.jpg', '.jpeg', '.gif', '.bmp']
        image_files = [f for f in files
                      if any(f.lower().endswith(ext) for ext in image_extensions)]
        
        if image_files:
            print(f"\n이미지 파일 {len(image_files)}개 발견")
            for image_file in image_files:
                image_path = os.path.join(self.input_dir, image_file)
                try:
                    self.process_image_file(image_path, image_file)
                except Exception as e:
                    print(f"  이미지 처리 오류 ({image_file}): {e}")
        
        if not pdf_files and not image_files:
            print("처리할 파일이 없습니다.")
    
    def generate_excel_report(self):
        """엑셀 리포트 생성 (파일별, 분류별, 순서 유지)"""
        # 데이터 준비
        rows = []
        
        if not self.file_campaigns:
            print("경고: 리포트할 데이터가 없습니다.")
            return None
        
        for filename, campaigns in self.file_campaigns.items():
            # 파일명에서 확장자 제거 및 정리
            file_base = os.path.splitext(filename)[0]
            # 파일명 정리 (예: "메타_10월_IO" -> "메타")
            if '_' in file_base:
                file_name = file_base.split('_')[0]
            else:
                file_name = file_base
            
            # 분류별로 그룹화 (순서 유지)
            categorized = defaultdict(list)
            for campaign_name, amount, category, y_pos in campaigns:
                categorized[category].append((campaign_name, amount, y_pos))
            
            # 분류 순서: dm, isa, an, 기타 (알파벳 순)
            base_order = ['dm', 'isa', 'an']
            other_categories = sorted([c for c in categorized.keys() if c not in base_order])
            category_order = [c for c in base_order if c in categorized] + other_categories
            
            for category in category_order:
                if category not in categorized:
                    continue
                
                # y_pos 기준으로 정렬 (원본 순서 유지)
                category_campaigns = sorted(categorized[category], key=lambda x: x[2])
                
                for campaign_name, amount, _ in category_campaigns:
                    rows.append({
                        '파일명': file_name,
                        '분류': category.upper(),
                        '캠페인명': campaign_name,
                        '금액': amount
                    })
        
        if not rows:
            print("경고: 리포트할 데이터가 없습니다.")
            return None
        
        # DataFrame 생성
        try:
            df = pd.DataFrame(rows)
            
            # 엑셀 파일 저장
            excel_path = os.path.join(self.output_dir, 'campaign_report.xlsx')
            with pd.ExcelWriter(excel_path, engine='openpyxl') as writer:
                df.to_excel(writer, index=False, sheet_name='캠페인 리포트')
            
            print(f"\n엑셀 리포트 저장됨: {excel_path}")
            return excel_path
        except Exception as e:
            print(f"엑셀 리포트 생성 오류: {e}")
            return None
    
    def run(self):
        """전체 프로세스 실행"""
        print("=" * 60)
        print("캠페인 분석 시작")
        print("=" * 60)
        
        # 파일 처리
        self.process_files()
        
        total_campaigns = sum(len(campaigns) for campaigns in self.file_campaigns.values())
        print(f"\n총 {total_campaigns}개의 캠페인 정보 추출됨")
        
        if not self.file_campaigns:
            print("경고: 추출된 캠페인 정보가 없습니다.")
            return
        
        # 엑셀 리포트 생성
        excel_path = self.generate_excel_report()
        
        # 요약 출력
        print("\n" + "=" * 60)
        print("파일별 요약")
        print("=" * 60)
        
        for filename, campaigns in self.file_campaigns.items():
            file_base = os.path.splitext(filename)[0]
            if '_' in file_base:
                file_name = file_base.split('_')[0]
            else:
                file_name = file_base
            
            print(f"\n[{file_name}]")
            
            # 분류별 집계
            categorized = defaultdict(lambda: {'count': 0, 'total': 0})
            for _, amount, category, _ in campaigns:
                categorized[category]['count'] += 1
                categorized[category]['total'] += amount
            
            # 기본 분류 순서대로 출력 (dm, isa, an)
            base_categories = ['dm', 'isa', 'an']
            for category in base_categories:
                if category in categorized:
                    info = categorized[category]
                    print(f"  {category.upper()}: {info['count']}개, 총액: {info['total']:,.0f}")
            
            # 기타 분류 출력
            other_categories = [c for c in sorted(categorized.keys()) if c not in base_categories]
            for category in other_categories:
                info = categorized[category]
                print(f"  {category.upper()}: {info['count']}개, 총액: {info['total']:,.0f}")
        
        print("\n" + "=" * 60)
        print("분석 완료!")
        print(f"결과 파일은 '{self.output_dir}' 디렉토리에 저장되었습니다.")
        print("=" * 60)


def main():
    """메인 함수 (패키지 설치 시 사용)"""
    import sys
    
    # 명령줄 인자 처리
    if len(sys.argv) > 1:
        # 인자로 파일 또는 디렉토리가 주어진 경우
        input_path = sys.argv[1]
        
        if os.path.isfile(input_path):
            # 파일인 경우: 파일이 있는 디렉토리를 input_dir로 사용
            input_dir = os.path.dirname(os.path.abspath(input_path))
            if not input_dir:
                input_dir = '.'
        elif os.path.isdir(input_path):
            # 디렉토리인 경우
            input_dir = input_path
        else:
            print(f"오류: '{input_path}'는 유효한 파일 또는 디렉토리가 아닙니다.")
            return
    else:
        # 인자가 없으면 현재 디렉토리 사용
        input_dir = '.'
    
    analyzer = CampaignAnalyzer(input_dir=input_dir)
    analyzer.run()


if __name__ == "__main__":
    # 자동 디버깅 모드 (의존성 확인)
    import subprocess
    poppler_ok = shutil.which('pdftoppm') or get_poppler_path()
    tesseract_ok = find_tesseract_platform() or get_tesseract_path()
    
    if not poppler_ok:
        print("경고: Poppler가 설치되지 않았습니다.")
        print("  python setup_dependencies.py 를 실행하여 설치하세요.")
    
    if not tesseract_ok:
        print("경고: Tesseract가 설치되지 않았습니다.")
        print("  이미지 OCR이 작동하지 않을 수 있습니다.")
        print("  python setup_dependencies.py 를 실행하여 설치하세요.")
    
    main()
