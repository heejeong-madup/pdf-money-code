from __future__ import annotations

import contextlib
import io
import tempfile
import zipfile
from pathlib import Path
from typing import Dict, List

import pandas as pd
import streamlit as st

from campaign_analyzer_ai_v3_final import ImprovedHybridAnalyzer
from runtime_utils import load_api_key


APP_TITLE = "Money Code Analyzer"
SUPPORTED_UPLOAD_TYPES = ["pdf", "png", "jpg", "jpeg"]
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
EXCEL_SUFFIXES = {".xlsx", ".xls"}


def detect_api_key() -> str | None:
    return load_api_key(
        ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        fallback_file=Path(__file__).resolve().parent / "api_key.txt",
    )


def unique_name(existing_names: set[str], original_name: str) -> str:
    path = Path(original_name)
    stem = path.stem or "uploaded_file"
    suffix = path.suffix
    candidate = f"{stem}{suffix}"
    index = 1

    while candidate in existing_names:
        candidate = f"{stem}_{index}{suffix}"
        index += 1

    existing_names.add(candidate)
    return candidate


def classify_output(file_name: str) -> str:
    suffix = Path(file_name).suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return "image"
    if suffix in EXCEL_SUFFIXES:
        return "excel"
    return "other"


def collect_outputs(output_dir: Path) -> List[Dict]:
    files: List[Dict] = []
    if not output_dir.exists():
        return files

    for path in sorted(output_dir.iterdir(), key=lambda item: item.name.lower()):
        if not path.is_file():
            continue
        files.append(
            {
                "name": path.name,
                "kind": classify_output(path.name),
                "bytes": path.read_bytes(),
                "size": path.stat().st_size,
            }
        )
    return files


def build_zip(files: List[Dict]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for file_info in files:
            archive.writestr(file_info["name"], file_info["bytes"])
    return buffer.getvalue()


def mime_type(file_name: str) -> str:
    suffix = Path(file_name).suffix.lower()
    if suffix == ".png":
        return "image/png"
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if suffix == ".xlsx":
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if suffix == ".xls":
        return "application/vnd.ms-excel"
    return "application/octet-stream"


def filter_outputs(outputs: List[Dict], selection: str) -> List[Dict]:
    if selection == "Images only":
        return [item for item in outputs if item["kind"] == "image"]
    if selection == "Excel only":
        return [item for item in outputs if item["kind"] == "excel"]
    return [item for item in outputs if item["kind"] in {"image", "excel"}]


def run_analysis(uploaded_files, use_ai: bool, api_key: str | None) -> Dict:
    logs = io.StringIO()
    saved_input_names: List[str] = []

    with tempfile.TemporaryDirectory() as temp_dir:
        root_dir = Path(temp_dir)
        input_dir = root_dir / "input"
        output_dir = root_dir / "output"
        input_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)

        seen_names: set[str] = set()
        for uploaded_file in uploaded_files:
            target_name = unique_name(seen_names, uploaded_file.name)
            saved_input_names.append(target_name)
            (input_dir / target_name).write_bytes(uploaded_file.getvalue())

        with contextlib.redirect_stdout(logs), contextlib.redirect_stderr(logs):
            analyzer = ImprovedHybridAnalyzer(
                input_dir=str(input_dir),
                output_dir=str(output_dir),
                api_key=api_key,
                use_ai=use_ai,
            )
            effective_ai = analyzer.use_ai
            analyzer.run()

        outputs = collect_outputs(output_dir)

    return {
        "input_names": saved_input_names,
        "outputs": outputs,
        "logs": logs.getvalue().strip(),
        "effective_ai": effective_ai,
    }


def format_file_size(size_bytes: int) -> str:
    size = float(size_bytes)
    units = ["B", "KB", "MB", "GB"]
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size_bytes} B"


def render_header() -> None:
    st.markdown(
        """
        <style>
        .hero {
            padding: 1.4rem 1.5rem;
            border-radius: 24px;
            background: linear-gradient(135deg, #f4efe6 0%, #dfeeda 100%);
            border: 1px solid rgba(54, 76, 58, 0.14);
            margin-bottom: 1rem;
        }
        .hero h1 {
            margin: 0;
            color: #233228;
            font-size: 2.1rem;
        }
        .hero p {
            margin: 0.45rem 0 0 0;
            color: #4f5f54;
            font-size: 1rem;
        }
        .mini-note {
            color: #5b6d61;
            font-size: 0.92rem;
        }
        </style>
        <div class="hero">
            <h1>Money Code Analyzer</h1>
            <p>Upload PDF or image files, review the generated results, and download only the formats you want.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_sidebar(default_ai_enabled: bool) -> tuple[bool, str | None]:
    with st.sidebar:
        st.subheader("Run Options")
        st.caption("The app runs locally with your OCR and PDF tools.")

        api_key_detected = detect_api_key()
        api_key_input = st.text_input(
            "Gemini API Key",
            type="password",
            placeholder="Optional",
            help="If empty, the app uses env vars or api_key.txt.",
        ).strip()

        use_ai = st.toggle(
            "Use AI image assist",
            value=default_ai_enabled,
            help="Gemini-based assist is applied to image inputs. PDF analysis stays on the existing pipeline.",
        )

        if api_key_input:
            st.success("This run will use the API key you entered.")
        elif api_key_detected:
            st.success("A Gemini API key was found in local config.")
        else:
            st.info("Without an API key, image analysis automatically falls back to OCR mode.")

        st.markdown("---")
        st.markdown("**Required Local Tools**")
        st.markdown("- `Tesseract OCR`")
        st.markdown("- `Poppler`")
        st.markdown("- Python packages in `requirements.txt`")

        st.markdown("---")
        st.markdown("**Run Command**")
        st.code("streamlit run streamlit_app.py", language="bash")

    return use_ai, api_key_input or api_key_detected


def render_metrics(result: Dict) -> None:
    outputs = result["outputs"]
    image_outputs = [item for item in outputs if item["kind"] == "image"]
    excel_outputs = [item for item in outputs if item["kind"] == "excel"]

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Uploads", len(result["input_names"]))
    col2.metric("Image Outputs", len(image_outputs))
    col3.metric("Excel Outputs", len(excel_outputs))
    col4.metric("Mode", "AI" if result["effective_ai"] else "OCR")


def render_downloads(result: Dict) -> None:
    outputs = result["outputs"]
    download_selection = st.radio(
        "Choose download bundle",
        ["Images + Excel", "Images only", "Excel only"],
        horizontal=True,
    )

    selected_outputs = filter_outputs(outputs, download_selection)
    if not selected_outputs:
        st.warning("No files match the selected bundle.")
        return

    zip_bytes = build_zip(selected_outputs)
    st.download_button(
        "Download selected ZIP",
        data=zip_bytes,
        file_name="money_code_results.zip",
        mime="application/zip",
        use_container_width=True,
    )

    st.caption(
        f"{len(selected_outputs)} files, total "
        f"{format_file_size(sum(item['size'] for item in selected_outputs))}"
    )


def render_image_tab(image_outputs: List[Dict]) -> None:
    if not image_outputs:
        st.info("No image outputs were generated.")
        return

    columns = st.columns(2)
    for index, image_info in enumerate(image_outputs):
        with columns[index % 2]:
            st.image(image_info["bytes"], caption=image_info["name"], use_container_width=True)
            st.download_button(
                f"Download {image_info['name']}",
                data=image_info["bytes"],
                file_name=image_info["name"],
                mime=mime_type(image_info["name"]),
                key=f"download_image_{index}",
                use_container_width=True,
            )


def render_excel_tab(excel_outputs: List[Dict]) -> None:
    if not excel_outputs:
        st.info("No Excel outputs were generated.")
        return

    for index, excel_info in enumerate(excel_outputs):
        st.markdown(f"**{excel_info['name']}**")
        try:
            preview_df = pd.read_excel(io.BytesIO(excel_info["bytes"]))
            st.dataframe(preview_df, use_container_width=True, height=320)
        except Exception as exc:
            st.warning(f"Could not preview the Excel file: {exc}")

        st.download_button(
            f"Download {excel_info['name']}",
            data=excel_info["bytes"],
            file_name=excel_info["name"],
            mime=mime_type(excel_info["name"]),
            key=f"download_excel_{index}",
            use_container_width=True,
        )


def render_logs(logs: str) -> None:
    if not logs:
        st.info("No runtime logs were captured.")
        return
    st.code(logs, language="text")


def main() -> None:
    st.set_page_config(page_title=APP_TITLE, layout="wide")
    render_header()

    default_ai_enabled = detect_api_key() is not None
    use_ai, api_key = render_sidebar(default_ai_enabled)

    if "analysis_result" not in st.session_state:
        st.session_state.analysis_result = None

    upload_col, action_col = st.columns([2.2, 1])
    with upload_col:
        uploaded_files = st.file_uploader(
            "Upload PDF or image files",
            type=SUPPORTED_UPLOAD_TYPES,
            accept_multiple_files=True,
            help="Upload multiple files to process them in one batch.",
        )
    with action_col:
        st.markdown("<div class='mini-note'>Upload files, then run the analyzer.</div>", unsafe_allow_html=True)
        run_clicked = st.button("Run Analysis", type="primary", use_container_width=True)
        clear_clicked = st.button("Clear Results", use_container_width=True)

    if clear_clicked:
        st.session_state.analysis_result = None
        st.rerun()

    if run_clicked:
        if not uploaded_files:
            st.warning("Upload at least one PDF or image file first.")
        else:
            with st.spinner("Analyzing files and building outputs..."):
                try:
                    st.session_state.analysis_result = run_analysis(
                        uploaded_files=uploaded_files,
                        use_ai=use_ai,
                        api_key=api_key,
                    )
                except Exception as exc:
                    st.session_state.analysis_result = {
                        "input_names": [file.name for file in uploaded_files],
                        "outputs": [],
                        "logs": str(exc),
                        "effective_ai": False,
                    }
                    st.error(f"Analysis failed: {exc}")

    result = st.session_state.analysis_result
    if not result:
        st.info("Results will appear here after you upload files and click `Run Analysis`.")
        return

    render_metrics(result)

    if result["input_names"]:
        st.caption("Inputs: " + ", ".join(result["input_names"]))

    render_downloads(result)

    image_outputs = [item for item in result["outputs"] if item["kind"] == "image"]
    excel_outputs = [item for item in result["outputs"] if item["kind"] == "excel"]

    tab1, tab2, tab3 = st.tabs(["Image Outputs", "Excel Outputs", "Runtime Logs"])
    with tab1:
        render_image_tab(image_outputs)
    with tab2:
        render_excel_tab(excel_outputs)
    with tab3:
        render_logs(result["logs"])


if __name__ == "__main__":
    main()
