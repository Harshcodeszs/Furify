# Furify

**Furify** is a web-based dog breed identification system with a standalone mobile PWA shell. Users can upload a dog photo or use live camera capture, and the backend predicts the breed using a two-stage EfficientNet-B0 pipeline.

## Tech Stack

* **Frontend:** HTML, CSS, Vanilla JavaScript (plus standalone PWA shell: `manifest.json`, `sw.js`, `pwa-shell.css`, `pwa-shell.js`)
* **Backend:** Python, FastAPI, Uvicorn
* **Machine Learning:** PyTorch, EfficientNet-B0 (120 Stanford Dogs breeds, `224 × 224` input)
* **Database & Storage:** Supabase (private `scans` bucket, `profiles`, `breed`, `scan`, `scan_result`)
* **Bot Protection:** Cloudflare Turnstile
* **Image Processing:** Pillow (PIL)
* **Deployment:** Render (Auto-Deploy from `main`)

## Key Safeguards

* Strict **JPEG / PNG / WebP** image format allowlist verified before decoding and storage upload.
* **10 MB** upload size limit and **25 MP** pixel limit checked prior to full decoding.
* Two-stage inference: ImageNet dog gatekeeper followed by the 120-breed classifier.
* Confidence threshold (`0.35`) and minimum prediction gap (`0.15`) for uncertain results.
* Server-side Cloudflare Turnstile verification and guest scan limit (`3` scans).

## Local Setup

### 1. Backend

```powershell
# Activate virtual environment
.venv\Scripts\activate

# Start the FastAPI server
.venv\Scripts\python.exe -m uvicorn backend.app.main:app --reload --port 8000
```

### 2. Frontend

```powershell
cd frontend
python -m http.server 5500
```

Open `http://localhost:5500` in your browser.

## Testing

Run the full unit test suite from the project root:

```powershell
# Python backend tests (29/29)
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v

# JavaScript frontend tests (31/31)
node --test tests/*.test.cjs
```

## Deployment

* **Live URL:** `https://furify-hf1l.onrender.com`
* **Auto-Deploy:** Merging or pushing to `main` on GitHub automatically triggers a Render rebuild.
* **Production Checklist:** Ensure `furify-hf1l.onrender.com` is listed in your Cloudflare Turnstile widget's allowed hostnames.