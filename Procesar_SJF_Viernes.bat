@echo off
chcp 65001 >nul
echo ====================================================
echo    MONITOR SEMANAL SJF - JURISPRUDENCIAS Y TESIS
echo ====================================================
echo.

cd /d "%~dp0"
if not exist "Entradas_SJF" mkdir "Entradas_SJF"

if "%~1"=="" (
    echo Buscando compilaciones oficiales pendientes en Entradas_SJF...
    python sjf_estudiantes.py
    set EXIT_CODE=%ERRORLEVEL%
) else (
    echo Archivo recibido: %~1
    copy /Y "%~1" "Entradas_SJF\%~nx1" >nul 2>&1
    python sjf_estudiantes.py --archivo "%~1"
    set EXIT_CODE=%ERRORLEVEL%
)

echo.
if "%EXIT_CODE%"=="2" (
    echo No habia archivos nuevos en Entradas_SJF\.
    echo.
    echo Descarga la compilacion semanal oficial de este viernes en:
    echo   https://sjfsemanal.scjn.gob.mx/
    echo.
    echo Luego arrastrala sobre Procesar_SJF_Viernes.bat o guardala en Entradas_SJF\.
    echo.
    choice /C SN /M "Deseas abrir sjfsemanal.scjn.gob.mx ahora"
    if errorlevel 2 goto abrir_dash
    start "" "https://sjfsemanal.scjn.gob.mx/"
    goto abrir_dash
)

if not "%EXIT_CODE%"=="0" (
    echo Ocurrio un error al procesar el archivo. Revisa sjf-estudiantes.log
    pause
    exit /b %EXIT_CODE%
)

:abrir_dash
echo ====================================================
echo      ABRIENDO PESTANA JURISPRUDENCIAS Y TESIS...
echo ====================================================
start "" "Resumenes_Semanales\index.html#sjf"
exit /b 0
