# Google Drive Sync

سكربت بيعمل sync من فولدر لوكال لفولدر على Google Drive:
- يرفع الجديد بنفس شكل الفولدرات.
- مفيش تكرار: لو الملف موجود على الدرايف بيتعرف عليه.
- الملف المتعدل بيترفع مكان القديم (نفس الملف على الدرايف، المحتوى القديم بيتشال).
- `--delete`: اللي يتمسح لوكال يتمسح من الدرايف (يروح Trash).
- `--interval`: يشتغل بشكل دوري كل N ثانية.

## نسخة الويندوز (أيقونة جنب الساعة) — `drive_sync_tray.pyw`
- بيشتغل في الخلفية من غير شاشة سودا، وبيفتح لوحده مع الويندوز.
- القائمة (كليك يمين على الأيقونة): Start / Stop / Pause / Sync now / Report / Settings / Start with Windows / Exit.
- لون الأيقونة: أخضر = متزامن، أزرق = بيرفع، أصفر = متوقف مؤقتًا، رمادي = واقف، أحمر = فيه خطأ.
- التقرير: رفع كام، اتحدث كام، فاضل كام، وعدد الأخطاء.
- خفيف: بيقارن تاريخ التعديل والحجم بس، وبين كل فحص والتاني مش بيعمل حاجة.

**التشغيل:** حط `credentials.json` جنب الملفات، ودبل كليك على `install_windows.bat`.
أول مرة هيسألك على الفولدر اللوكال ولينك فولدر الدرايف، وهيفتح المتصفح لتسجيل الدخول.
الإعدادات بتتحفظ في `config.json`، واللوج في `drive_sync.log`.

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
