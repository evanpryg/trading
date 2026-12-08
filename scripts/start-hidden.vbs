' Starlight AI Core - jalankan supervisor tanpa jendela (dipakai Task Scheduler saat logon).
Option Explicit
Dim fso, sh, root, py, rc
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
py = root & "\.venv\Scripts\python.exe"
If Not fso.FileExists(py) Then
  WScript.Quit 1
End If
sh.CurrentDirectory = root
' migrasi dulu (tunggu selesai), lalu supervisor di latar belakang (jendela tersembunyi)
rc = sh.Run("""" & py & """ -m starlight_agent migrate", 0, True)
If rc <> 0 Then
  WScript.Quit rc
End If
sh.Run """" & py & """ -m starlight_agent supervisor", 0, False
WScript.Quit 0
