' Launches the IPH T&M Billing web server in the background with NO console window.
' Used both for auto-start at logon (a copy lives in your Startup folder) and to
' start the app on demand (double-click this file). Open http://127.0.0.1:8770
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "C:\Users\jhole\OneDrive - Interior Plumbing & Heating LTD\Claude\TM_Billing"
py = sh.ExpandEnvironmentStrings("%USERPROFILE%") & "\tm-billing-venv\Scripts\python.exe"
' window style 0 = hidden. python.exe (not pythonw) keeps a real stderr so uvicorn runs.
sh.Run """" & py & """ -m uvicorn app.main:app --host 127.0.0.1 --port 8770 --log-level warning", 0, False
