# Entradas Semanales — Semanario Judicial de la Federación (SJF)

Los portales oficiales de la SCJN (`sjfsemanal.scjn.gob.mx`, `sjf2.scjn.gob.mx`, `repositorio.scjn.gob.mx`) cuentan con protección anti-bots (Imperva WAF), por lo que este monitor procesa de forma **100% fiel y sin bloqueos** las descargas oficiales semanales.

## Cómo actualizar cada viernes (3 pasos)

1. **Descarga la compilación oficial del viernes:**
   Abre [https://sjfsemanal.scjn.gob.mx/](https://sjfsemanal.scjn.gob.mx/), selecciona el viernes de la semana y haz clic en **"Descarga aquí la compilación de las tesis de la semana"** (PDF). También puedes usar archivos **CSV / ZIP** del Repositorio de Datos Abiertos de la SCJN o **JSON**.
2. **Carga el archivo:**
   - **En GitHub (automático):** Sube el archivo a esta carpeta `Entradas_SJF/` desde tu PC o desde el navegador en GitHub (`Add file -> Upload files`). GitHub Actions se ejecuta al instante, resume las jurisprudencias y tesis con Gemini y actualiza el dashboard.
   - **En tu PC (local):** Arrastra el archivo PDF/CSV encima de `Procesar_SJF_Viernes.bat` (o guárdalo aquí y dale doble clic al `.bat`).
3. **Consulta el resumen:**
   Abre `Resumenes_Semanales/index.html` y cambia a la pestaña **Jurisprudencias & Tesis (Viernes)**.

## ¿Qué criterios incluye?

- **Obligatorios en Quintana Roo (paso directo):** Jurisprudencias de la **SCJN**, de los **Plenos Regionales de la Región Centro-Sur** (competente para el 27° Circuito / Q.Roo) y de los **Tribunales Colegiados del Vigésimo Séptimo Circuito**.
- **Tesis Aisladas de SCJN / Centro-Sur / 27° Circuito (paso directo):** marcadas como *Orientadoras*.
- **Otros Circuitos / Región Centro-Norte:** filtrados automáticamente con Gemini para incluir solo criterios nacionales de valor formativo (amparo, constitucional, derechos humanos, procesal/fiscal/laboral federal).
