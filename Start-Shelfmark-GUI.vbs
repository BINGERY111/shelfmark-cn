Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = scriptDir

pyExe = scriptDir & "\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(pyExe) Then
  pyExe = scriptDir & "\.venv\Scripts\python.exe"
End If

cmd = """" & pyExe & """ """ & scriptDir & "\launch_window.py"""
shell.Run cmd, 0, False
