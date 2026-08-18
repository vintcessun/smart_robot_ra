$ErrorActionPreference = 'Stop'

$source = @'
using System;
using System.Runtime.InteropServices;

public static class JLinkRtt
{
    private const string Dll = @"G:\Renesas\Installers\RFP_V32400\Programming Tools\Renesas Flash Programmer V3.24\JLinkARM.dll";

    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern int JLINKARM_EMU_SelectByUSBSN(UInt32 serial);
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern IntPtr JLINKARM_Open();
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern void JLINKARM_Close();
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern int JLINKARM_ExecCommand(byte[] command, byte[] response, int responseSize);
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern int JLINKARM_DEVICE_GetIndex(byte[] deviceName);
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern int JLINKARM_SelDevice(int deviceIndex);
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern int JLINKARM_TIF_Select(int tif);
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern void JLINKARM_SetSpeed(int speedKhz);
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern int JLINKARM_Connect();
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern void JLINKARM_Go();
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern int JLINK_RTTERMINAL_Control(UInt32 command, IntPtr parameter);
    [DllImport(Dll, CallingConvention = CallingConvention.Cdecl)]
    public static extern int JLINK_RTTERMINAL_Read(UInt32 channel, byte[] buffer, UInt32 bufferSize);
}
'@

Add-Type -TypeDefinition $source
[JLinkRtt]::JLINKARM_EMU_SelectByUSBSN(1087418902) | Out-Null
$openError = [JLinkRtt]::JLINKARM_Open()
if ($openError -ne [IntPtr]::Zero) {
    throw [Runtime.InteropServices.Marshal]::PtrToStringAnsi($openError)
}

try {
    $ascii = [Text.Encoding]::ASCII
    $command = $ascii.GetBytes("device = R7KA8P1KF_CPU0`0")
    $response = New-Object byte[] 256
    $execStatus = [JLinkRtt]::JLINKARM_ExecCommand($command, $response, $response.Length)
    $tifStatus = [JLinkRtt]::JLINKARM_TIF_Select(1)
    [JLinkRtt]::JLINKARM_SetSpeed(1500)
    $connectStatus = [JLinkRtt]::JLINKARM_Connect()
    Write-Output "J-Link exec=$execStatus tif=$tifStatus connect=$connectStatus response=$($ascii.GetString($response).Trim([char]0))"
    [JLinkRtt]::JLINKARM_Go()

    $status = [JLinkRtt]::JLINK_RTTERMINAL_Control(0, [IntPtr]::Zero)
    Write-Output "RTT start status=$status"
    $buffer = New-Object byte[] 4096
    $end = [DateTime]::UtcNow.AddSeconds(8)
    while ([DateTime]::UtcNow -lt $end) {
        $count = [JLinkRtt]::JLINK_RTTERMINAL_Read(0, $buffer, $buffer.Length)
        if ($count -gt 0) {
            [Console]::Write($ascii.GetString($buffer, 0, $count))
        } else {
            Start-Sleep -Milliseconds 50
        }
    }
    [JLinkRtt]::JLINK_RTTERMINAL_Control(1, [IntPtr]::Zero) | Out-Null
}
finally {
    [JLinkRtt]::JLINKARM_Close()
}
