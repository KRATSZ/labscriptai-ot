param([switch]$SaveFrames, [switch]$LongCapture)
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null=[Windows.Media.Capture.MediaCapture,Windows.Media.Capture,ContentType=WindowsRuntime]
$null=[Windows.Media.Capture.Frames.MediaFrameReader,Windows.Media.Capture,ContentType=WindowsRuntime]
$null=[Windows.Media.Capture.MediaCaptureInitializationSettings,Windows.Media.Capture,ContentType=WindowsRuntime]
$null=[Windows.Devices.Enumeration.DeviceInformation,Windows.Devices.Enumeration,ContentType=WindowsRuntime]
if($SaveFrames){
 $null=[Windows.Graphics.Imaging.BitmapEncoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
 $null=[Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]
 $out=[Console]::OpenStandardOutput()
}
$generic=[System.WindowsRuntimeSystemExtensions].GetMethods()|Where-Object {$_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetGenericArguments().Count -eq 1 -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -like 'IAsyncOperation*'}|Select-Object -First 1
function Op($o,[Type]$t){
 $task=$generic.MakeGenericMethod($t).Invoke($null,@($o))
 if(!$task.Wait(8000)){throw 'timeout'}
 return ,$task.Result
}
$action=[System.WindowsRuntimeSystemExtensions].GetMethods()|Where-Object {$_.Name -eq 'AsTask' -and !$_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'}|Select-Object -First 1
function Done($o){$task=$action.Invoke($null,@($o));if(!$task.Wait(8000)){throw 'action timeout'}}
$name=$env:FLEX_CAMERA_NAME
$all=Op ([Windows.Devices.Enumeration.DeviceInformation]::FindAllAsync([Windows.Devices.Enumeration.DeviceClass]::VideoCapture)) ([Windows.Devices.Enumeration.DeviceInformationCollection])
$dev=@($all|Where-Object {$_.Name -eq $name})
if($dev.Count -ne 1){throw 'missing or ambiguous camera'}
$s=[Windows.Media.Capture.MediaCaptureInitializationSettings]::new()
$s.VideoDeviceId=$dev[0].Id
$s.StreamingCaptureMode=[Windows.Media.Capture.StreamingCaptureMode]::Video
$s.SharingMode=[Windows.Media.Capture.MediaCaptureSharingMode]::SharedReadOnly
$s.MemoryPreference=[Windows.Media.Capture.MediaCaptureMemoryPreference]::Cpu
# Request compressed USB streams on the cameras, scoped to
# this reader. If a different application owns it, leave that session alone.
if($name -in @('1080P USB Camera','4K Camera','UGREEN Camera')){$s.SharingMode=[Windows.Media.Capture.MediaCaptureSharingMode]::ExclusiveControl}
$cap=[Windows.Media.Capture.MediaCapture]::new()
try{
 try{Done ($cap.InitializeAsync($s))}
 catch{
  if($s.SharingMode -eq 'SharedReadOnly'){throw}
  $cap.Dispose()
  $cap=[Windows.Media.Capture.MediaCapture]::new()
  $s.SharingMode=[Windows.Media.Capture.MediaCaptureSharingMode]::SharedReadOnly
  Done ($cap.InitializeAsync($s))
 }
 $src=$null
 foreach($item in $cap.FrameSources){if($item.Value.Info.SourceKind -eq 'Color' -and $item.Value.Info.MediaStreamType -eq 'VideoRecord'){$src=$item.Value;break}}
 if(!$src){throw 'no color video'}
 if($s.SharingMode -eq 'ExclusiveControl'){
  $width=if($name -eq 'UGREEN Camera'){1280}elseif($name -eq '1080P USB Camera'){1280}else{1920}
  $height=if($name -eq 'UGREEN Camera'){720}elseif($name -eq '1080P USB Camera'){960}else{1080}
  $subtype='NV12'
  $choices=foreach($f in $src.SupportedFormats){
   if($f.Subtype -eq $subtype -and $f.VideoFormat.Width -eq $width -and $f.VideoFormat.Height -eq $height -and ($f.FrameRate.Numerator/$f.FrameRate.Denominator) -ge 15){$f}
  }
  $fmt=$choices|Sort-Object {[math]::Abs(20-$_.FrameRate.Numerator/$_.FrameRate.Denominator)}|Select-Object -First 1
  if($fmt){try{Done ($src.SetFormatAsync($fmt))}catch{}}
 }
 $reader=Op ($cap.CreateFrameReaderAsync($src,'BGRA8')) ([Windows.Media.Capture.Frames.MediaFrameReader])
 $st=Op ($reader.StartAsync()) ([Windows.Media.Capture.Frames.MediaFrameReaderStartStatus])
 if($st.ToString() -ne 'Success'){throw $st}
 $clock=[Diagnostics.Stopwatch]::StartNew()
 $seen=0
 # Include camera warm-up, kernel startup and the final clock probes.
 $limit=if($LongCapture){120}else{60}
 while($clock.Elapsed.TotalSeconds -lt $limit){
  $frame=$reader.TryAcquireLatestFrame()
  if(!$frame){if($clock.Elapsed.TotalSeconds -gt $seen+8){throw 'no frames'};Start-Sleep -Milliseconds 5;continue}
  $seen=$clock.Elapsed.TotalSeconds
  $at=-1
  if($null -ne $frame.SystemRelativeTime){$at=[long]($frame.SystemRelativeTime.Ticks/10000)}
  $tick=[long]([Diagnostics.Stopwatch]::GetTimestamp()*1000.0/[Diagnostics.Stopwatch]::Frequency)
  $bmp=$null
  $ms=$null
  $stream=$null
  try{
   if($at -ge 0 -and $SaveFrames){
    $bmp=$frame.VideoMediaFrame.SoftwareBitmap
    if(!$bmp){throw 'no bitmap'}
    $ms=[Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
    $enc=Op ([Windows.Graphics.Imaging.BitmapEncoder]::CreateAsync([Windows.Graphics.Imaging.BitmapEncoder]::JpegEncoderId,$ms)) ([Windows.Graphics.Imaging.BitmapEncoder])
    $enc.SetSoftwareBitmap($bmp)
    $w=[math]::Min($bmp.PixelWidth,480)
    $enc.BitmapTransform.ScaledWidth=$w
    $enc.BitmapTransform.ScaledHeight=[int]($bmp.PixelHeight*$w/$bmp.PixelWidth)
    Done ($enc.FlushAsync())
    $ms.Seek(0)
    $stream=[System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($ms)
    $hdr=[Text.Encoding]::ASCII.GetBytes(('FRAME '+$ms.Size+' '+$at+' '+$tick+[char]10))
    $out.Write($hdr,0,$hdr.Length)
    $stream.CopyTo($out)
    $out.Flush()
   }elseif($at -ge 0){[Console]::WriteLine("$at $tick")}
  }finally{
   if($stream){$stream.Dispose()}
   if($ms){$ms.Dispose()}
   if($bmp){$bmp.Dispose()}
   $frame.Dispose()
  }
  Start-Sleep -Milliseconds 5
 }
}finally{if($reader){$reader.Dispose()};$cap.Dispose()}
