"""Read-only Windows data volumes for WSL. Never traverse DrvFS as a POSIX user."""
import base64
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

_PS = '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'
_UNAVAILABLE = '无法验证本机数据盘。请检查盘符和 Windows 访问权限，确认 WSL 互操作可用。'
_CHANGED = '数据盘或目录已变化，请撤销原位置后重新选择。'


def is_root(raw):
    return bool(re.fullmatch(r'[D-Zd-z]:[\\/]', raw))


def available():
    return (sys.platform == 'linux' and 'microsoft' in os.uname().release.lower()
            and Path(_PS).is_file())


# The script is constant. Paths enter only as JSON on stdin. Keep no-delete
# handles open on all components, reject reparse points including junctions.
_SCRIPT = r"""
$ErrorActionPreference='Stop'
$req=[Console]::ReadLine() | ConvertFrom-Json
[Console]::OutputEncoding=New-Object System.Text.UTF8Encoding($false)
Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class DeskVolume {
    [StructLayout(LayoutKind.Sequential)]
    public struct Info {
        public uint attrs;
        public System.Runtime.InteropServices.ComTypes.FILETIME created,accessed,written;
        public uint serial,high,low,links,indexHigh,indexLow;
    }
    [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
    static extern SafeFileHandle CreateFile(string name,uint access,uint share,IntPtr sa,
                                           uint disposition,uint flags,IntPtr template);
    [DllImport("kernel32.dll",SetLastError=true)]
    static extern bool GetFileInformationByHandle(SafeFileHandle h,out Info info);
    [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
    static extern bool GetVolumeNameForVolumeMountPoint(string root,System.Text.StringBuilder dest,uint size);
    public static string Volume(string root) {
        var dest=new System.Text.StringBuilder(64);
        if(!GetVolumeNameForVolumeMountPoint(root,dest,64)) throw new IOException();
        return dest.ToString();
    }
    public static Info Check(SafeFileHandle h) {
        Info i;
        if(h.IsInvalid || !GetFileInformationByHandle(h,out i)) throw new IOException();
        return i;
    }
    public static SafeFileHandle Open(string name,bool dir,bool root,uint serial,int limit) {
        SafeFileHandle h=CreateFile(name,dir?128u:0x80000000u,1,IntPtr.Zero,3,0x02200000,IntPtr.Zero);
        try {
            Info i=Check(h);
            if (((i.attrs & 16)!=0)!=dir || (i.attrs & 1024)!=0 ||
                (!root && ((i.attrs & 0x1006)!=0 || i.serial!=serial)) ||
                (!dir && (i.links!=1 || i.high!=0 || i.low>limit))) throw new IOException();
            return h;
        } catch { h.Dispose(); throw; }
    }
    public static string Data(SafeFileHandle h,int limit) {
        using(FileStream stream=new FileStream(h,FileAccess.Read)) {
            if(stream.Length>limit) throw new IOException();
            using(BinaryReader r=new BinaryReader(stream)) {
                return Convert.ToBase64String(r.ReadBytes(limit+1));
            }
        }
    }
}
'@
$drive=[System.IO.DriveInfo]::new([string]$req.root)
if($drive.DriveType -ne 'Fixed' -or $drive.DriveFormat -ne 'NTFS'){throw 'unsupported'}
$vol=[DeskVolume]::Volume($drive.Name)
if($vol -eq [DeskVolume]::Volume([IO.Path]::GetPathRoot([Environment]::SystemDirectory))){throw 'system drive'}
$handles=@()
try {
    $path=$drive.Name
    $h=[DeskVolume]::Open($path,$true,$true,0,0)
    $handles+=$h
    $serial=([DeskVolume]::Check($h)).serial
    $result=@{volume=$vol;serial=$serial}
    if($req.op -ne 'identity' -and $req.serial -eq $serial -and $req.volume -eq $vol){
        for($i=0;$i -lt $req.parts.Count;$i++){
            $part=$req.parts[$i]
            $path=[IO.Path]::Combine($path,$part)
            $isDir=($req.op -eq 'list' -or $i -lt ($req.parts.Count-1))
            $h=[DeskVolume]::Open($path,$isDir,$false,$serial,$req.limit)
            $handles+=$h
        }
        if($req.op -eq 'list'){
            $items=New-Object System.Collections.ArrayList
            $dir=[IO.DirectoryInfo]::new($path)
            $n=0
            foreach($item in $dir.EnumerateFileSystemInfos()){
                $n++
                if($n -gt 2000){break}
                if(([int]$item.Attributes -band 0x1406) -ne 0){continue}
                $folder=($item -is [IO.DirectoryInfo])
                if(!$folder -and $item.Length -gt $req.limit){continue}
                [void]$items.Add(@{name=$item.Name;folder=$folder})
            }
            $result.items=$items.ToArray()
            $result.limited=($n -gt 2000)
        }else{
            $result.data=[DeskVolume]::Data($h,$req.limit)
        }
    }
    if($vol -ne [DeskVolume]::Volume($drive.Name)){throw 'drive changed'}
    [Console]::WriteLine(($result|ConvertTo-Json -Depth 4 -Compress))
} finally {
    foreach($h in $handles){$h.Dispose()}
}
"""


def _volume(number):
    return '\\\\?\\Volume{' + str(uuid.UUID(int=number)) + '}\\'


def _call(root, op, parts=(), limit=0, entry=None):
    if not is_root(root) or not available():
        raise ValueError(_UNAVAILABLE)
    if any(re.search(r'[<>|"?*~:/\\]', x) or re.fullmatch(
            r'(?i)(?:con|aux|nul|prn|com[0-9¹²³]|lpt[0-9¹²³]) *(?:\..*)?', x) for x in parts):
        raise ValueError('请选择标准 Windows 路径。')
    payload = dict(root=root, op=op, parts=parts, limit=limit)
    if entry:
        payload.update(serial=entry['dev'], volume=_volume(entry['ino']))
    try:
        result = subprocess.run(
            [_PS, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', _SCRIPT],
            input=(json.dumps(payload)+'\n').encode('ascii'), capture_output=True, timeout=15, cwd='/mnt/c')
        if result.returncode:
            raise ValueError
        value = json.loads(result.stdout)
        volume = value['volume']
        identity = (int(value['serial']), uuid.UUID(volume[11:-2]).int)
        if not all(identity) or _volume(identity[1]).casefold() != volume.casefold():
            raise ValueError
    except (ValueError, TypeError, KeyError, OSError, subprocess.TimeoutExpired):
        raise ValueError(_UNAVAILABLE) from None
    if entry and identity != (entry['dev'], entry['ino']):
        raise ValueError(_CHANGED)
    if op != 'identity' and ('items' if op == 'list' else 'data') not in value:
        raise ValueError(_UNAVAILABLE)
    return value, identity


def identity(root):
    return _call(root, 'identity')[1]


def listing(entry, parts, term, component, safe_name, limit):
    value, _ = _call(entry['path'], 'list', parts, limit, entry)
    names, folders = [], []
    for item in value['items']:
        name = item['name']
        if not component(name) or term not in name.casefold():
            continue
        if len(names)+len(folders) >= 40:
            value['limited'] = True
            break
        if item['folder']:
            folders.append(name)
        elif safe_name(name):
            names.append(name)
    return dict(names=sorted(names), folders=sorted(folders), limited=value['limited'])


def read(entry, parts, limit):
    value, _ = _call(entry['path'], 'read', parts, limit, entry)
    return base64.b64decode(value['data'], validate=True)
