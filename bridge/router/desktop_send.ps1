# Windows PowerShell 5.1, single STA process. All input goes to the selected native window.
$ErrorActionPreference='Stop'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,System.Windows.Forms
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class DesktopUi {
 [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
 [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h,int cmd);
 [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
 [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr h,uint flags);
 [DllImport("user32.dll", EntryPoint="PostMessageW", ExactSpelling=true)] public static extern bool PostMessage(IntPtr h,int m,IntPtr w,IntPtr l);

}
'@
function elements($r,$type){
 $cond=[Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ControlTypeProperty,[Windows.Automation.ControlType]::$type)
 $r.FindAll([Windows.Automation.TreeScope]::Descendants,$cond)
}
function valueOf($e){
 $v=$null
 if($e.TryGetCurrentPattern([Windows.Automation.ValuePattern]::Pattern,[ref]$v)){return $v.Current.Value}
}
function invokeUI($e){$e.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()}
function documentUI {
 $docs=@(elements $root Document | Where-Object {(valueOf $_) -match '^https://127\.0\.0\.1:\d+/'})
 if($docs.Count -ne 1){throw 'Antigravity desktop document unavailable.'}
 $docs[0]
}
function selectChat($id){
 $d=documentUI
 $rx='^https://127\.0\.0\.1:\d+/c/'+[regex]::Escape($id)+'(?:\?|$)'
 if((valueOf $d) -notmatch $rx){
  $links=@(elements $d Hyperlink|Where-Object {(valueOf $_) -match $rx})
  if($links.Count -ne 1){throw 'Show the bound chat in the Antigravity sidebar.'}
  invokeUI $links[0]
 }
 for($i=0;$i -lt 45;$i++){
  Start-Sleep -Milliseconds 100
  $d=documentUI
  if((valueOf $d) -match $rx){return $d}
 }
 throw 'Antigravity did not open the specified chat.'
}

function assertTarget {
 $current=documentUI
 if((valueOf $current) -notmatch $script:targetRegex){throw 'The active desktop conversation changed.'}
}
function composer($d){
 $boxes=@(elements $d ComboBox|Where-Object {$_.Current.Name -in @('Message input','消息输入框')})
 if($boxes.Count -ne 1){throw 'The desktop message editor is unavailable.'}
 $boxes[0]
}
function sendButton($d){
 $buttons=@(elements $d Button|Where-Object {$_.Current.Name -in @('发送消息','Send message','Send Message') -and $_.Current.IsEnabled})
 if($buttons.Count -ne 1){throw 'Desktop Send is unavailable; check the chat or any active generation.'}
 $buttons[0]
}
function checkFocus($box){
 if([DesktopUi]::GetForegroundWindow() -ne $handle -or ![Windows.Automation.Automation]::Compare($box,[Windows.Automation.AutomationElement]::FocusedElement)){throw 'The desktop editor lost focus.'}
}
[Console]::InputEncoding=[Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$uncertain=$false
try{
 $p=@(Get-Process Antigravity | Where-Object { $_.MainWindowHandle -ne 0 })
 if ($p.Count -ne 1) {throw 'Open exactly one Antigravity desktop window.'}
 $handle=$p[0].MainWindowHandle
 if ([DesktopUi]::IsIconic($handle)){[void][DesktopUi]::ShowWindow($handle,9)}
 $root=[Windows.Automation.AutomationElement]::FromHandle($p[0].MainWindowHandle)
 $request=[Console]::In.ReadToEnd()|ConvertFrom-Json
 $id=[guid]::ParseExact($request.peer,'D').ToString()
 $script:targetRegex='^https://127\.0\.0\.1:\d+/c/'+[regex]::Escape($id)+'(?:\?|$)'
 $d=selectChat $id
 $box=composer $d
 if((valueOf $box)){throw 'The target chat already has a draft.'}
 $buttons=@(elements $d Button|ForEach-Object {$_.Current.Name})
 if($buttons -contains '发送消息' -or $buttons -contains 'Send message'){throw 'The composer already contains a draft or an attachment.'}
 if($buttons -match '^(Cancel \(Ctrl\+D\)|Stop generating|停止生成|取消生成|停止响应)'){throw 'The target chat is busy.'}
 $box.SetFocus()
 Start-Sleep -Milliseconds 100
 assertTarget
 checkFocus $box
 $task=[string]$request.task
 if(!$task -or $task -match '[\x00-\x1f\x7f]'){throw 'Desktop input currently requires a single line without control characters.'}
 # WM_CHAR cannot activate a different application. Recheck the draft and ID before invoking Send.
 for($i=0;$i -lt $task.Length;$i++){
  if(($i % 32) -eq 0){assertTarget;checkFocus $box}
  if(![DesktopUi]::PostMessage($handle,258,[IntPtr][int]$task[$i],[IntPtr]1)){throw 'Could not enter the desktop draft.'}
 }
 for($i=0;$i -lt 40 -and (valueOf $box) -cne $task;$i++){Start-Sleep -Milliseconds 75}
 if((valueOf $box) -cne $task){throw 'Desktop draft differs from the requested task. Inspect the draft.'}
 $send=sendButton $d
 assertTarget
 checkFocus $box
 if((valueOf $box) -cne $task){throw 'The draft changed before submission.'}
 $uncertain=$true
 invokeUI $send
 @{submitted=$true}|ConvertTo-Json -Compress
}catch{
 @{submitted=$false;uncertain=$uncertain;error=$_.Exception.Message}|ConvertTo-Json -Compress
}
