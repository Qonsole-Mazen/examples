# Google Drive Sync

سكربت بيعمل sync من فولدر لوكال لفولدر على Google Drive:
- يرفع الجديد بنفس شكل الفولدرات.
- مفيش تكرار: لو الملف موجود على الدرايف بيتعرف عليه.
- الملف المتعدل بيترفع مكان القديم (نفس الملف على الدرايف، المحتوى القديم بيتشال).
- `--delete`: اللي يتمسح لوكال يتمسح من الدرايف (يروح Trash).
- `--interval`: يشتغل بشكل دوري كل N ثانية.

## الإعداد
1. `pip install -r requirements.txt`
2. من Google Cloud Console: فعّل **Google Drive API**، واعمل OAuth Client ID نوع **Desktop app**، ونزّل الملف باسم `credentials.json` جنب السكربت.
3. ID الفولدر من لينكه: `drive.google.com/drive/folders/<ID>`

## التشغيل
```bash
# مرة واحدة
python drive_sync.py --local "D:/MyFiles" --drive-folder <ID>

# كل دقيقة + مسح المحذوف
python drive_sync.py --local "D:/MyFiles" --drive-folder <ID> --interval 60 --delete
```
أول مرة هيفتح المتصفح لتسجيل الدخول، وبعدها بيحفظ `token.json`.
