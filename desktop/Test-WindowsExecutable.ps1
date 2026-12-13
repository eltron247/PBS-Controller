param(
    [Parameter(Mandatory)]
    [string] $Executable
)

$ErrorActionPreference = 'Stop'
$executablePath = (Resolve-Path -LiteralPath $Executable).ProviderPath

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class PbsControllerWindow
{
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern int GetClassName(IntPtr window, StringBuilder name, int capacity);
}
'@

$configDirectory = [IO.Directory]::CreateTempSubdirectory('pbs-controller-smoke-')
$launcher = $null
try {
    $startInfo = [Diagnostics.ProcessStartInfo]::new($executablePath)
    $startInfo.UseShellExecute = $false
    $startInfo.WorkingDirectory = $configDirectory.FullName
    $startInfo.Environment['APPDATA'] = $configDirectory.FullName
    $launcher = [Diagnostics.Process]::Start($startInfo)

    # PyInstaller's one-file bootloader runs the graphical app in its child process.
    $timer = [Diagnostics.Stopwatch]::StartNew()
    while ($timer.Elapsed.TotalSeconds -lt 30 -and -not $launcher.HasExited) {
        $children = Get-CimInstance -ClassName Win32_Process -Filter "ParentProcessId = $($launcher.Id)"
        foreach ($child in $children) {
            if ($child.ExecutablePath -ne $executablePath) { continue }

            $application = Get-Process -Id $child.ProcessId -ErrorAction SilentlyContinue
            if ($null -eq $application) { continue }

            $window = $application.MainWindowHandle
            if ($window -eq [IntPtr]::Zero) { continue }

            $className = [Text.StringBuilder]::new(256)
            $null = [PbsControllerWindow]::GetClassName($window, $className, $className.Capacity)
            # The setup prompt is a Tk window. Native error dialogs have a different window class.
            if ($application.MainWindowTitle -ne 'PBS Controller' -or $className.ToString() -ne 'TkTopLevel') {
                throw "Unexpected launcher window '$($application.MainWindowTitle)' ($className)."
            }

            if (-not $application.CloseMainWindow() -or -not $launcher.WaitForExit(10000) -or $launcher.ExitCode -ne 0) {
                throw 'The executable did not exit cleanly when first-run setup was cancelled.'
            }
            Write-Output 'The packaged PBS Controller opened its first-run setup and exited cleanly.'
            return
        }
        Start-Sleep -Milliseconds 250
    }

    if ($launcher.HasExited) {
        throw "The executable exited with code $($launcher.ExitCode) before opening first-run setup."
    }
    throw 'Timed out waiting for the packaged PBS Controller to open first-run setup.'
} finally {
    if ($null -ne $launcher) {
        if (-not $launcher.HasExited) {
            $launcher.Kill($true)
            $launcher.WaitForExit()
        }
        $launcher.Dispose()
    }
    if (-not [IO.Directory]::EnumerateFileSystemEntries($configDirectory.FullName).GetEnumerator().MoveNext()) {
        $configDirectory.Delete()
    }
}
