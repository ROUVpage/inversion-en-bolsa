$ErrorActionPreference = 'Stop'
$taskName = 'MacroDesk Auto Start'
$script = Join-Path $PSScriptRoot 'start_app.ps1'

$service = New-Object -ComObject Schedule.Service
$service.Connect()
$folder = $service.GetFolder('\')
$definition = $service.NewTask(0)
$definition.Settings.Enabled = $true
$definition.Settings.Hidden = $true
$definition.Settings.StartWhenAvailable = $true
$trigger = $definition.Triggers.Create(9)
$trigger.Enabled = $true
$action = $definition.Actions.Create(0)
$action.Path = 'powershell.exe'
$action.Arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $script + '"'
$folder.RegisterTaskDefinition($taskName, $definition, 6, $null, $null, 3, $null) | Out-Null
Write-Output "Tarea '$taskName' creada. Se iniciara al iniciar sesion de Windows."
