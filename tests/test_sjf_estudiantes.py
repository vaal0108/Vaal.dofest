import csv
import importlib.util
import io
import json
import os
import tempfile
import unittest
import zipfile
from bs4 import BeautifulSoup

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_module(name, filename):
    path = os.path.join(ROOT_DIR, filename)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sjf = _load_module("sjf_estudiantes_test", "sjf_estudiantes.py")
dof = _load_module("dof_estudiantes_test", "dof-estudiantes.py")


SAMPLE_SJF_TEXT = """
Suprema Corte de Justicia de la Nación
Semanario Judicial de la Federación

Registro digital: 2031001
Instancia: Pleno
Duodécima Época
Materia(s): Constitucional, Amparo
Tesis: P./J. 12/2026 (12a.)
Fuente: Semanario Judicial de la Federación.
Tipo: Jurisprudencia

SUSPENSIÓN EN AMPARO INDIRECTO. PROCEDE CONCEDERLA CONTRA NORMAS GENERALES QUE RESTRINJAN DERECHOS FUNDAMENTALES.

Hechos: Diversas personas promovieron juicio de amparo indirecto contra un decreto federal que restringió garantías procesales.

Criterio jurídico: El Pleno de la Suprema Corte determina que procede la suspensión provisional cuando se acredite apariencia del buen derecho.

Justificación: Lo anterior garantiza la eficacia del juicio de amparo conforme al artículo 107 constitucional.

Acción de inconstitucionalidad 99/2025. 10 de noviembre de 2026. Unanimidad de votos.
Esta tesis se publicó el viernes 11 de diciembre de 2026 a las 10:16 horas en el Semanario Judicial de la Federación.

Registro digital: 2031002
Instancia: Pleno Regional en Materias Administrativa y Civil de la Región Centro-Sur, con residencia en la Ciudad de México
Duodécima Época
Materia(s): Administrativa
Tesis: PR.A.C.CS. J/45 A (12a.)
Fuente: Semanario Judicial de la Federación.
Tipo: Jurisprudencia

LICENCIAS DE CONSTRUCCIÓN. EL SILENCIO ADMINISTRATIVO NO IMPIDE IMPUGNAR LA NEGATIVA FICTA EN EL JUICIO CONTENCIOSO.

Hechos: Dos Tribunales Colegiados sostuvieron criterios discrepantes sobre el cómputo del plazo para impugnar la negativa ficta.

Criterio jurídico: El Pleno Regional de la Región Centro-Sur resuelve que el plazo corre a partir de la notificación expresa.

Justificación: Así se protege el derecho de acceso a la justicia previsto en el artículo 17 constitucional.

Contradicción de criterios 18/2026. 19 de noviembre de 2026. Unanimidad.
Esta tesis se publicó el viernes 11 de diciembre de 2026 a las 10:16 horas en el Semanario Judicial de la Federación.

Registro digital: 2031003
Instancia: Tribunales Colegiados de Circuito
Duodécima Época
Materia(s): Laboral
Tesis: XXVII.1o.15 L (12a.)
Fuente: Semanario Judicial de la Federación.
Tipo: Aislada

INDEMNIZACIÓN LABORAL EN QUINTANA ROO. CÓMPUTO DEL SALARIO INTEGRADO CUANDO EXISTEN PROPINAS HABITUALES.

Hechos: Una persona trabajadora del sector turístico en Cancún demandó el pago de indemnización constitucional.

Criterio jurídico: Este Tribunal Colegiado determina que las propinas habituales acreditadas integran el salario base.

Justificación: De conformidad con los artículos 84 y 346 de la Ley Federal del Trabajo.

Amparo directo 412/2026. Primer Tribunal Colegiado del Vigésimo Séptimo Circuito. 5 de noviembre de 2026.
Esta tesis se publicó el viernes 11 de diciembre de 2026 a las 10:16 horas en el Semanario Judicial de la Federación.
"""


class TestSJFEstudiantes(unittest.TestCase):
    def test_parsear_texto_sjf_jurisprudencia_y_aislada(self):
        items = sjf.parsear_texto_sjf(SAMPLE_SJF_TEXT)
        self.assertEqual(len(items), 3)

        p1, p2, p3 = items
        self.assertEqual(p1["registro_digital"], "2031001")
        self.assertEqual(p1["tipo_criterio"], "Jurisprudencia")
        self.assertEqual(p1["clave_tesis"], "P./J. 12/2026 (12a.)")
        self.assertIn("Constitucional", p1["materia"])
        self.assertIn("SUSPENSIÓN EN AMPARO INDIRECTO", p1["rubro"])
        self.assertIn("amparo indirecto", p1["hechos"])
        self.assertIn("apariencia del buen derecho", p1["criterio_juridico"])
        self.assertIn("artículo 107", p1["justificacion"])
        self.assertEqual(p1["fecha_publicacion"], "2026-12-11")
        self.assertEqual(p1["url"], "https://sjf2.scjn.gob.mx/detalle/tesis/2031001")

        self.assertEqual(p2["registro_digital"], "2031002")
        self.assertEqual(p2["tipo_criterio"], "Jurisprudencia")
        self.assertEqual(p2["clave_tesis"], "PR.A.C.CS. J/45 A (12a.)")
        self.assertIn("Región Centro-Sur", p2["instancia"])

        self.assertEqual(p3["registro_digital"], "2031003")
        self.assertEqual(p3["tipo_criterio"], "Tesis Aislada")
        self.assertEqual(p3["clave_tesis"], "XXVII.1o.15 L (12a.)")

    def test_leer_csv_y_zip_y_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            # CSV con BOM
            csv_path = os.path.join(tmp, "tesis_2026-12-11.csv")
            buf = io.StringIO()
            writer = csv.DictWriter(
                buf,
                fieldnames=["registroDigital", "tesis", "tipo", "instancia", "materia", "rubro", "texto", "fechaPublicacion"],
            )
            writer.writeheader()
            writer.writerow({
                "registroDigital": "2032001",
                "tesis": "1a./J. 3/2026 (12a.)",
                "tipo": "Jurisprudencia",
                "instancia": "Primera Sala",
                "materia": "Penal",
                "rubro": "PRISIÓN PREVENTIVA OFICIOSA. CRITERIO DE REVISIÓN.",
                "texto": "Hechos: Un acusado solicitó revisión. Criterio jurídico: Procede revisar. Justificación: Art. 19 CPEUM.",
                "fechaPublicacion": "viernes 11 de diciembre de 2026",
            })
            with open(csv_path, "wb") as f:
                f.write("\ufeff".encode("utf-8") + buf.getvalue().encode("utf-8"))

            items_csv = sjf.leer_csv_sjf(csv_path)
            self.assertEqual(len(items_csv), 1)
            self.assertEqual(items_csv[0]["registro_digital"], "2032001")
            self.assertEqual(items_csv[0]["tipo_criterio"], "Jurisprudencia")
            self.assertEqual(items_csv[0]["fecha_publicacion"], "2026-12-11")
            self.assertIn("Un acusado solicitó revisión", items_csv[0]["hechos"])

            # ZIP con CSV dentro
            zip_path = os.path.join(tmp, "export_scjn.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.write(csv_path, arcname="datos/tesis.csv")
            items_zip = sjf.leer_csv_sjf(zip_path)
            self.assertEqual(len(items_zip), 1)
            self.assertEqual(items_zip[0]["registro_digital"], "2032001")

            # JSON
            json_path = os.path.join(tmp, "tesis_2026-12-11.json")
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump({
                    "tesis": [{
                        "registro_digital": "2032002",
                        "clave_tesis": "I.1o.A.10 A (12a.)",
                        "tipo": "Aislada",
                        "instancia": "Tribunales Colegiados de Circuito",
                        "materia": "Administrativa",
                        "rubro": "COMPETENCIA FEDERAL EN LICITACIONES.",
                        "texto": "Criterio de un tribunal del primer circuito.",
                    }]
                }, f, ensure_ascii=False)
            items_json = sjf.leer_json_sjf(json_path)
            self.assertEqual(len(items_json), 1)
            self.assertEqual(items_json[0]["registro_digital"], "2032002")
            self.assertEqual(items_json[0]["tipo_criterio"], "Tesis Aislada")
            self.assertEqual(items_json[0]["fecha_publicacion"], "2026-12-11")

    def test_clasificar_competencia_y_obligatoriedad(self):
        scjn_j = sjf.clasificar_competencia_sjf({
            "registro_digital": "1",
            "instancia": "Pleno",
            "clave_tesis": "P./J. 1/2026 (12a.)",
            "tipo_criterio": "Jurisprudencia",
        })
        self.assertEqual(scjn_j["instancia_corta"], "SCJN")
        self.assertTrue(scjn_j["pasa_directo"])
        self.assertEqual(scjn_j["obligatoriedad_qroo"], "Obligatoria en Q.Roo")
        self.assertEqual(scjn_j["nivel_alerta"], "Alta")

        cs_j = sjf.clasificar_competencia_sjf({
            "registro_digital": "2",
            "instancia": "Pleno Regional en Materias Penal y de Trabajo de la Región Centro-Sur",
            "clave_tesis": "PR.P.T.CS. J/8 P (12a.)",
            "tipo_criterio": "Jurisprudencia",
        })
        self.assertEqual(cs_j["instancia_corta"], "Pleno Regional Centro-Sur")
        self.assertTrue(cs_j["pasa_directo"])
        self.assertEqual(cs_j["obligatoriedad_qroo"], "Obligatoria en Q.Roo")
        self.assertEqual(cs_j["nivel_alerta"], "Alta")

        qroo_a = sjf.clasificar_competencia_sjf({
            "registro_digital": "3",
            "instancia": "Tribunales Colegiados de Circuito",
            "clave_tesis": "XXVII.2o.5 C (12a.)",
            "tipo_criterio": "Tesis Aislada",
            "precedentes": "Amparo directo 12/2026. Segundo Tribunal Colegiado del Vigésimo Séptimo Circuito.",
        })
        self.assertEqual(qroo_a["instancia_corta"], "27° Circuito (Q.Roo)")
        self.assertTrue(qroo_a["pasa_directo"])
        self.assertEqual(qroo_a["obligatoriedad_qroo"], "Orientadora")
        self.assertEqual(qroo_a["nivel_alerta"], "Media")

        cn_j = sjf.clasificar_competencia_sjf({
            "registro_digital": "4",
            "instancia": "Pleno Regional en Materias Administrativa y Civil de la Región Centro-Norte",
            "clave_tesis": "PR.A.C.CN. J/22 A (12a.)",
            "tipo_criterio": "Jurisprudencia",
        })
        self.assertEqual(cn_j["instancia_corta"], "Pleno Regional (Otra Región)")
        self.assertFalse(cn_j["pasa_directo"])
        self.assertEqual(cn_j["obligatoriedad_qroo"], "Orientadora")

        otro_tcc = sjf.clasificar_competencia_sjf({
            "registro_digital": "5",
            "instancia": "Tribunales Colegiados de Circuito",
            "clave_tesis": "III.1o.A.5 A (12a.)",
            "tipo_criterio": "Jurisprudencia",
            "precedentes": "Primer Tribunal Colegiado en Materia Administrativa del Tercer Circuito (Jalisco).",
        })
        self.assertEqual(otro_tcc["instancia_corta"], "TCC (Otro Circuito)")
        self.assertFalse(otro_tcc["pasa_directo"])
        self.assertEqual(otro_tcc["obligatoriedad_qroo"], "Orientadora")

    def test_guardar_resumen_sjf_y_fusion_idempotente(self):
        with tempfile.TemporaryDirectory() as tmp:
            c1 = {
                "registro_digital": "2031001",
                "clave_tesis": "P./J. 12/2026 (12a.)",
                "tipo_criterio": "Jurisprudencia",
                "instancia": "Pleno",
                "instancia_corta": "SCJN",
                "obligatoriedad_qroo": "Obligatoria en Q.Roo",
                "nivel_alerta": "Alta",
                "epoca": "Duodécima Época",
                "fecha_publicacion": "2026-12-11",
                "rubro_oficial": "RUBRO OFICIAL <script>alert(1)</script>",
                "url": "https://sjf2.scjn.gob.mx/detalle/tesis/2031001",
                "titulo_claro": "Suspensión en amparo <script>xss()</script>",
                "de_que_trata": "Explica cuándo procede la suspensión provisional.",
                "hechos_resumen": "Un grupo promovió amparo indirecto.",
                "criterio_practico": "Útil para medidas cautelares en amparo.",
                "materias": ["Constitucional", "Amparo"],
                "puntos_clave": ["Aplica en todo México", "Obligatoria en Q.Roo"],
            }
            path = sjf.guardar_resumen_sjf(
                {}, [c1], fecha_corta="2026-12-11", actualizar_dash=False, resumenes_dir=tmp
            )
            self.assertTrue(os.path.exists(path))
            html = open(path, encoding="utf-8").read()
            self.assertNotIn("<script>alert(1)</script>", html)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
            self.assertIn('data-tipo="jurisprudencia"', html)
            self.assertIn('data-instancia="scjn"', html)
            self.assertIn('data-obligatoria="obligatoria en q.roo"', html)
            self.assertIn('data-materias="Constitucional|Amparo"', html)
            self.assertIn("../../cursor/roundynormal.cur", html)
            self.assertIn("../../index.html#sjf", html)

            # Fusionar un segundo criterio en la misma fecha sin perder el primero ni duplicar
            c2 = dict(c1, registro_digital="2031003", tipo_criterio="Tesis Aislada",
                      instancia_corta="27° Circuito (Q.Roo)", obligatoriedad_qroo="Orientadora",
                      titulo_claro="Propinas en salario integrado")
            sjf.guardar_resumen_sjf(
                {}, [c2], fecha_corta="2026-12-11", regenerar=False, actualizar_dash=False, resumenes_dir=tmp
            )
            soup = BeautifulSoup(open(path, encoding="utf-8").read(), "html.parser")
            data_tag = soup.find("script", id="sjf-report-data")
            self.assertIsNotNone(data_tag)
            registros = {c["registro_digital"] for c in json.loads(data_tag.string)}
            self.assertEqual(registros, {"2031001", "2031003"})

    def test_dashboard_unificado_preserva_dof_y_agrega_sjf(self):
        with tempfile.TemporaryDirectory() as tmp:
            dof_dir = os.path.join(tmp, "2026-12")
            os.makedirs(dof_dir, exist_ok=True)
            dof_file = os.path.join(dof_dir, "Resumen_DOF_2026-12-08.html")
            with open(dof_file, "w", encoding="utf-8") as f:
                f.write(
                    '<html><body><div class="content-area">'
                    '<a href="../index.html" class="back-link">Regresar</a>'
                    '<details class="accordion"><summary>Reforma Federal</summary></details>'
                    '</div></body></html>'
                )

            criterio = {
                "registro_digital": "2031002",
                "clave_tesis": "PR.A.C.CS. J/45 A (12a.)",
                "tipo_criterio": "Jurisprudencia",
                "instancia": "Pleno Regional Región Centro-Sur",
                "instancia_corta": "Pleno Regional Centro-Sur",
                "obligatoriedad_qroo": "Obligatoria en Q.Roo",
                "nivel_alerta": "Alta",
                "epoca": "Duodécima Época",
                "fecha_publicacion": "2026-12-11",
                "rubro_oficial": "NEGATIVA FICTA.",
                "url": "https://sjf2.scjn.gob.mx/detalle/tesis/2031002",
                "titulo_claro": "Plazo contra negativa ficta",
                "de_que_trata": "Aclara el inicio del plazo.",
                "hechos_resumen": "Contradicción entre tribunales.",
                "criterio_practico": "Aplica en juicios administrativos.",
                "materias": ["Administrativa"],
                "puntos_clave": ["Obligatoria en Q.Roo"],
            }
            sjf.guardar_resumen_sjf(
                {}, [criterio], fecha_corta="2026-12-11", actualizar_dash=False, resumenes_dir=tmp
            )

            dof.actualizar_dashboard(tmp)
            with open(os.path.join(tmp, "index.html"), encoding="utf-8") as fh:
                dash_html = fh.read()
            for marker in [
                'class="window-stack"',
                'id="backTabSjf"',
                'id="backTabDof"',
                'id="dashboardView"',
                'id="sjfDashboardView"',
                "const REPORTS_DATA =",
                "const SJF_REPORTS_DATA =",
                ".theme-sjf",
                "function initSjfReportFilters",
                "2026-12-08",
                "2026-12-11",
                "Plazo contra negativa ficta",
                "Reforma Federal",
                "#ff69b4",
            ]:
                self.assertIn(marker, dash_html, f"Falta marcador esperado en dashboard: {marker}")

            # Asegurar que la pantalla de DOF esté 100% libre de pestañas internas o menciones a jurisprudencias
            self.assertNotIn('class="mode-tabs"', dash_html)
            self.assertNotIn('id="tabBtnSjf"', dash_html)
            soup = BeautifulSoup(dash_html, "html.parser")
            dof_view = soup.find("div", id="dashboardView")
            menu_bar = soup.find("div", class_="menu-bar")
            self.assertIsNotNone(dof_view)
            self.assertIsNotNone(menu_bar)
            self.assertNotIn("jurisprudencia", dof_view.get_text(" ", strip=True).lower())
            self.assertNotIn("jurisprudencia", menu_bar.get_text(" ", strip=True).lower())

    def test_parsear_html_bgbg(self):
        sample_html = """
        <p>En #ViernesdeTesis | 11 de diciembre de 2026, el Semanario Judicial publicó 62 criterios.</p>
        <h3>Suscríbete al boletín semanal en LinkedIn</h3>
        <h2>Tesis Resumidas</h2>
        <p>Registro digital: 2033092 / Tesis: P./J. 263/2026 (12a.)</p>
        <p>Jurisprudencia Suprema Corte de Justicia de la Nación</p>
        <p>La UIF puede bloquear cuentas bancarias para cumplir compromisos internacionales.</p>
        <p>La UIF puede solicitar el bloqueo cuando existan indicios suficientes de actividades ilícitas.</p>
        <p>Registro digital: 2033106 / Tesis: II.1o.P.3 K (12a.)</p>
        <p>Tesis Aislada Tribunales Colegiados de Circuito</p>
        <p>La persona juzgadora debe declarar expresamente cuando utilice inteligencia artificial generativa.</p>
        <p>Ante la ausencia de regulación específica, se acude a principios éticos de transparencia judicial.</p>
        <h3>Tesis publicadas</h3>
        <p>Texto extra que no debe agregarse.</p>
        """
        items = sjf.parsear_html_bgbg(
            sample_html, fecha_post="2026-12-11T15:00:00", post_url="https://bgbg.mx/test/"
        )
        self.assertEqual(len(items), 2)
        j, a = items
        self.assertEqual(j["registro_digital"], "2033092")
        self.assertEqual(j["clave_tesis"], "P./J. 263/2026 (12a.)")
        self.assertEqual(j["tipo_criterio"], "Jurisprudencia")
        self.assertIn("Suprema Corte", j["instancia"])
        self.assertIn("UIF puede bloquear", j["rubro"])
        self.assertIn("indicios suficientes", j["texto"])
        self.assertEqual(j["fecha_publicacion"], "2026-12-11")
        self.assertEqual(j["url"], "https://sjf2.scjn.gob.mx/detalle/tesis/2033092")

        self.assertEqual(a["registro_digital"], "2033106")
        self.assertEqual(a["tipo_criterio"], "Tesis Aislada")
        self.assertEqual(a["clave_tesis"], "II.1o.P.3 K (12a.)")
        self.assertNotIn("Texto extra", a["texto"])


if __name__ == "__main__":
    unittest.main()
