# Yaar Dictation - הכתבה קולית בעברית ובאנגלית

מחזיקים את **Ctrl הימני**, מדברים ועוזבים. הטקסט נכתב איפה שהסמן עומד, בכל תוכנה ב־Windows.
הכלי מזהה לבד אם דיברת עברית או אנגלית, והוא חינמי. זיהוי הדיבור נעשה דרך Groq (Whisper large-v3), עם מפתח חינמי אישי.

## הורדה

**[להורדת הגרסה האחרונה (Dictation.zip)](https://github.com/oferyaar/yaar-dictation/releases/latest/download/Dictation.zip)**

הוראות ההתקנה המלאות נמצאות בקובץ `Install Guide.pdf` שבתוך ה־ZIP.

## בקצרה

1. מחלצים את הקבצים ל־`C:\Dictation`
2. פותחים מפתח חינמי ב־https://console.groq.com/keys ומדביקים אותו ב־`config.ini`
3. לוחצים פעמיים על `install.bat`

אחרי ההתקנה, הכלי בודק לבד אם יש גרסה חדשה, ומתקין אותה רק אחרי שלוחצים על **Install update** בתפריט של האייקון.

---

Push-to-talk dictation for Windows (Hebrew + English, auto-detected). Hold Right Ctrl, speak, release - the text is typed at the cursor. Uses Groq's free Whisper API with your own key.
