# Money Code Analyzer

Streamlit app for uploading PDF or image files, running the campaign analyzer, and downloading generated image and Excel outputs.

## Main files

- `streamlit_app.py`: Streamlit dashboard entry point
- `campaign_analyzer_ai_v3_final.py`: hybrid analyzer with AI-assisted image processing
- `Campaign_analyzer.py`: legacy analyzer used for PDF parsing, OCR fallback, and Excel generation
- `runtime_utils.py`: shared runtime helpers
- `requirements.txt`: Python dependencies
- `packages.txt`: system packages required by Streamlit Community Cloud

## Local run

```bash
pip install -r requirements.txt
streamlit run streamlit_app.py
```

Open `http://localhost:8501`.

## Environment

Optional:

- `GEMINI_API_KEY`
- `GOOGLE_API_KEY`

If no API key is set, image analysis falls back to OCR mode.

## Streamlit Community Cloud deploy

1. Push this project to GitHub.
2. In Streamlit Community Cloud, choose `Create app`.
3. Select this repository and branch.
4. Set the main file path to `streamlit_app.py`.
5. Add any needed secrets in the app settings.

`packages.txt` installs the required system packages for OCR and PDF conversion:

- `poppler-utils`
- `tesseract-ocr`
- `tesseract-ocr-kor`
- `tesseract-ocr-eng`

## Notes

- End users only need the app link in their browser.
- `Tesseract` and `Poppler` must exist on the deployment server, not on the end user's PC.
- Generated outputs are created temporarily during each run and are not stored in the repository.
