# CDN Upload Quickstart (GitHub + jsDelivr)

## 1) Initialize git and push to GitHub

```powershell
git init
git add .
git commit -m "add kompetisi images and manifest generator"
git branch -M main
git remote add origin https://github.com/<owner>/<repo>.git
git push -u origin main
```

## 2) Generate CDN manifest

```powershell
.\.venv\Scripts\python build_manifest.py \
  --source kompetisi \
  --out manifest.cdn.json \
  --cdn-base "https://cdn.jsdelivr.net/gh/<owner>/<repo>@main/kompetisi"
```

## 3) Example URL format

- Banner:
`https://cdn.jsdelivr.net/gh/<owner>/<repo>@main/kompetisi/id-3-area-speed-challenge-2025/banner.jpeg`
- Photo:
`https://cdn.jsdelivr.net/gh/<owner>/<repo>@main/kompetisi/id-3-area-speed-challenge-2025/photo-1.jpeg`

## 4) API integration suggestion

Use `manifest.cdn.json` as source of truth for:
- `id`
- `banner_url`
- `photo_urls`

When you add/edit images, commit + push, then rerun `build_manifest.py`.
