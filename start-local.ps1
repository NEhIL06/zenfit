$ErrorActionPreference = 'Stop'

$projectRoot = $PSScriptRoot
$dockerCandidates = @(
    [IO.Path]::Combine($env:LOCALAPPDATA, 'Programs', 'DockerDesktop', 'resources', 'bin', 'docker.exe'),
    'C:\Program Files\Docker\Docker\resources\bin\docker.exe'
)
$docker = $null
foreach ($candidate in $dockerCandidates) {
    if ([IO.File]::Exists($candidate)) {
        $docker = $candidate
        break
    }
}
if (-not $docker) {
    throw 'Docker CLI was not found. Check the Docker Desktop installation.'
}

$dockerBin = [IO.Path]::GetDirectoryName($docker)
if ($env:Path -notlike "*$dockerBin*") {
    $env:Path = "$dockerBin;$env:Path"
}

[Console]::WriteLine("Using Docker CLI: $docker")
& $docker version --format '{{.Server.Version}}'
if ($LASTEXITCODE -ne 0) {
    throw 'Docker Desktop is not ready or this Windows account cannot access its engine.'
}

$composeFile = [IO.Path]::Combine($projectRoot, 'docker-compose.yml')
$localComposeFile = [IO.Path]::Combine($projectRoot, 'docker-compose.local.yml')
$composeArgs = @('compose', '--project-directory', $projectRoot, '--env-file', [IO.Path]::Combine($projectRoot, '.env'), '-f', $composeFile, '-f', $localComposeFile)
& $docker @composeArgs config --quiet
if ($LASTEXITCODE -ne 0) {
    throw 'Docker Compose configuration is invalid. Check the root .env file.'
}

$env:COMPOSE_BAKE = 'false'
$env:COMPOSE_PARALLEL_LIMIT = '1'
$buildServices = @('nginx', 'auth-service', 'speech-service', 'api-gateway', 'ai-engine', 'ai-worker')
foreach ($service in $buildServices) {
    [Console]::WriteLine("Building $service...")
    & $docker @composeArgs build $service
    if ($LASTEXITCODE -ne 0) {
        throw "The $service image did not build. Check the build output above."
    }
}

& $docker @composeArgs up -d --no-build --wait --wait-timeout 180
if ($LASTEXITCODE -ne 0) {
    throw 'The backend services did not start. Check the Compose output above.'
}

& $docker @composeArgs ps

$webDir = [IO.Path]::Combine($projectRoot, 'apps', 'web')
$nextCommand = [IO.Path]::Combine($webDir, 'node_modules', '.bin', 'next.cmd')
if (-not [IO.File]::Exists($nextCommand)) {
    & npm.cmd --prefix $webDir install
    if ($LASTEXITCODE -ne 0) {
        throw 'Web dependencies could not be installed.'
    }
}

[Console]::WriteLine('Starting the web app at http://localhost:3100 (Ctrl+C stops the web app).')
& npm.cmd --prefix $webDir run dev -- -p 3100
if ($LASTEXITCODE -ne 0) {
    throw 'The web app exited with an error.'
}
