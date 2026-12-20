param($bat, $out)
$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine = "cmd /c $bat > $out 2>&1"}
"ReturnValue=$($r.ReturnValue) Pid=$($r.ProcessId)"
