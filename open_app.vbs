' Desktop launcher: make sure the T&M Billing server is running, then open it
' in the default browser. Safe to double-click any time (a second server instance
' just exits if one is already running).
Set sh = CreateObject("WScript.Shell")
appdir = "C:\Users\jhole\OneDrive - Interior Plumbing & Heating LTD\Claude\TM_Billing"
sh.CurrentDirectory = appdir
py = sh.ExpandEnvironmentStrings("%USERPROFILE%") & "\tm-billing-venv\Scripts\python.exe"
' start the server hidden (harmless no-op if it's already up)
sh.Run """" & py & """ -m uvicorn app.main:app --host 127.0.0.1 --port 8770 --log-level warning", 0, False
WScript.Sleep 3500
' open the app in the default browser
sh.Run "http://127.0.0.1:8770", 1, False
