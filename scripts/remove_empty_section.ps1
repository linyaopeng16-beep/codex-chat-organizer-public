# Only a named, accessible sidebar menu inside the installed Codex application.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$element = [System.Windows.Automation.AutomationElement]
$tree = [System.Windows.Automation.TreeScope]
$control = [System.Windows.Automation.ControlType]
$walk = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$expand = $null
$opened = $false
$invoked = $false

function Find-CodexControlType($root, $type) {
    $byType = [System.Windows.Automation.PropertyCondition]::new($element::ControlTypeProperty,$type)
    return $root.FindAll($tree::Descendants,$byType)
}

function Find-CodexNamed($root, $level, $label) {
    $byName = [System.Windows.Automation.PropertyCondition]::new($element::NameProperty,$label)
    return $root.FindAll($level,$byName)
}

try {
    $group = [Console]::ReadLine() | ConvertFrom-Json
    if ($group -isnot [string] -or $group -cnotmatch '^[一-鿿A-Za-z0-9][一-鿿A-Za-z0-9_+#. -]{0,23}$') { throw 'name' }
    $label = "$group 的选项"
    $pids = @(Get-Process -Name 'ChatGPT','Codex' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -match '\\WindowsApps\\OpenAI\.Codex_[^\\]+\\app\\(ChatGPT|Codex)\.exe$' } |
        Select-Object -ExpandProperty Id)
    $windows = @($element::RootElement.FindAll($tree::Children,[System.Windows.Automation.Condition]::TrueCondition) |
        Where-Object { $_.Current.ProcessId -in $pids -and $_.Current.ClassName -eq 'Chrome_WidgetWin_1' -and -not $_.Current.IsOffscreen })
    $matched = @()
    foreach ($win in $windows) {
        foreach ($button in (Find-CodexNamed $win $tree::Descendants $label)) {
            if ($button.Current.ControlType -ne $control::Button) {continue}
            $nav = $walk.GetParent($button)
            $header = $walk.GetPreviousSibling($button)
            if ($nav.Current.ClassName -notmatch '(^| )sidebar-foreground( |$)' -or
                $header.Current.ControlType -ne $control::Text -or $header.Current.Name -cne $group) {continue}
            $matched += [pscustomobject]@{window=$win;button=$button}
        }
    }
    if ($matched.Count -ne 1) {throw 'scope'}
    $window = $matched[0].window
    $button = $matched[0].button
    if (@(Find-CodexControlType $window $control::Menu).Count) {
        [Console]::WriteLine('BUSY')
        exit 0
    }
    $expand = $button.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern)
    if ($expand.Current.ExpandCollapseState -ne 'Collapsed') {throw 'already open'}
    $expand.Expand()
    $opened = $true
    # Chromium populates menu roles and labels asynchronously after expansion.
    $item = $null
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    do {
        Start-Sleep -Milliseconds 90
        $menus = @(Find-CodexControlType $window $control::Menu)
        if ($menus.Count -gt 1) {throw 'ambiguous'}
        if ($menus.Count -eq 1 -and $menus[0].Current.Name -ceq $label) {
            $menu = $menus[0]
            $items = @(Find-CodexControlType $menu $control::MenuItem |
                Where-Object { $_.Current.Name -ceq '移除分区' })
            if ($items.Count -eq 1 -and -not $items[0].Current.IsOffscreen) {$item = $items[0]}
        }
    } while ($null -eq $item -and $clock.ElapsedMilliseconds -lt 1500)
    if ($null -eq $item) {throw 'action'}
    [Console]::WriteLine('READY')
    [Console]::Out.Flush()
    if ([Console]::ReadLine() -cne 'REMOVE') {exit 0}
    if ($expand.Current.ExpandCollapseState -ne 'Expanded' -or $button.Current.Name -cne $label -or
        $menu.Current.Name -cne $label -or $menu.Current.IsOffscreen -or
        $item.Current.Name -cne '移除分区' -or $item.Current.IsOffscreen -or -not $item.Current.IsEnabled) {throw 'changed'}
    $item.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
    $invoked = $true
    [Console]::WriteLine('INVOKED')
} catch {
    [Console]::WriteLine('SKIPPED_' + $_.InvocationInfo.ScriptLineNumber)
} finally {
    if ($opened -and -not $invoked) {
        try { if ($expand.Current.ExpandCollapseState -eq 'Expanded') { $expand.Collapse() } } catch {}
    }
}
