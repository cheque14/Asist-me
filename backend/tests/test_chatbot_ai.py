"""Offline tests for Gemini 2.5 Flash chatbot integration, tools, and security."""
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
import httpx

from backend.tests.test_appointment_workflow import load_app_module

BACKEND = Path(__file__).resolve().parents[1]


def load_chatbot_module():
    spec = importlib.util.spec_from_file_location("chatbot_ai_module", BACKEND / "chatbot_ai.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ChatbotAITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_module = load_app_module()
        cls.bot_module = load_chatbot_module()

    def setUp(self):
        self.bot_module._catalog_value = None
        self.bot_module._catalog_expires_at = 0

    def test_model_configuration_and_system_prompt_guardrails(self):
        self.assertEqual(self.bot_module.MODEL_NAME, "gemini-2.5-flash")
        self.assertEqual(self.bot_module.TEMPERATURE, 0.2)

        ahora = datetime(2026, 11, 29, 14, 30, tzinfo=self.bot_module.MEXICO_TZ)
        prompt = self.bot_module.construir_system_prompt(
            {"id": 5, "nombre": "Ana Pérez", "rol": "paciente"},
            ahora=ahora,
        )
        self.assertIn("2026-11-29", prompt)
        self.assertIn("14:30", prompt)
        self.assertIn("domingo", prompt.lower())
        self.assertIn("diagnósticos", prompt.lower())
        self.assertIn("confirmación", prompt.lower())
        self.assertNotIn("notas_clinicas", prompt)

    def test_tool_declarations_generate_cleanly_without_user_id_parameters(self):
        usuario = {"id": 5, "rol": "paciente", "perfil_id": 9}
        dummy_services = {
            name: Mock()
            for name in (
                "consultar_disponibilidad",
                "consultar_mis_citas",
                "agendar_cita",
                "cancelar_cita",
                "solicitar_reprogramacion",
            )
        }
        tools = self.bot_module.crear_herramientas_usuario(usuario, dummy_services)
        self.assertEqual(
            [fn.__name__ for fn in tools],
            [
                "consultar_disponibilidad",
                "consultar_mis_citas",
                "agendar_cita",
                "cancelar_cita",
                "solicitar_reprogramacion",
            ],
        )

        client = genai.Client(api_key="offline-test-key")
        for fn in tools:
            decl = genai_types.FunctionDeclaration.from_callable(client=client, callable=fn)
            props = (decl.parameters.properties or {}) if decl.parameters else {}
            self.assertNotIn("usuario_id", props)
            self.assertNotIn("paciente_id", props)
            if fn.__name__ == "agendar_cita":
                self.assertIn("servicio_id", props)

    def test_history_loads_last_messages_in_chronological_order(self):
        db = Mock()
        query = db.table.return_value
        for method in ("select", "eq", "order", "limit"):
            getattr(query, method).return_value = query
        # Supabase returns desc=True (newest first); loader must reverse to chronological.
        query.execute.return_value = types.SimpleNamespace(
            data=[
                {"id": 12, "mensaje_usuario": "Segundo mensaje", "respuesta_bot": "Segunda respuesta"},
                {"id": 11, "mensaje_usuario": "Primer mensaje", "respuesta_bot": "Primera respuesta"},
            ]
        )

        contents = self.bot_module.cargar_historial_chat(db, 5)
        db.table.assert_called_once_with("historial_chat")
        query.eq.assert_called_once_with("usuario_id", 5)
        query.limit.assert_called_once_with(6)
        self.assertEqual(
            [(c.role, c.parts[0].text) for c in contents],
            [
                ("user", "Primer mensaje"),
                ("model", "Primera respuesta"),
                ("user", "Segundo mensaje"),
                ("model", "Segunda respuesta"),
            ],
        )

    def test_function_calling_loop_executes_tool_with_authenticated_user_only(self):
        future_day = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%d")
        db = Mock()
        # History query returns empty list
        hist_q = Mock()
        for method in ("select", "eq", "order", "limit"):
            getattr(hist_q, method).return_value = hist_q
        hist_q.execute.return_value = types.SimpleNamespace(data=[{
            "id": 12,
            "mensaje_usuario": "Agéndame una cita",
            "respuesta_bot": (
                f"Revisa los datos de tu cita: Médico: Dr. Jairo; Especialidad: Odontología; "
                f"Servicio: Ortodoncia; Costo total: $850.00; Fecha: {future_day}; "
                "Hora: 10:00; Motivo: Control general. ¿Confirmas que la agende?"
            ),
        }])

        # Physicians table lookup for local time conversion on booking
        med_q = Mock()
        for method in ("select", "eq"):
            getattr(med_q, method).return_value = med_q
        med_q.execute.return_value = types.SimpleNamespace(data=[{"zona_horaria": "America/Mexico_City"}])

        serv_q = Mock()
        for method in ("select", "eq"):
            getattr(serv_q, method).return_value = serv_q
        serv_q.execute.return_value = types.SimpleNamespace(data=[{"id": 17}])

        chat_insert_q = Mock()
        chat_insert_q.execute.return_value = types.SimpleNamespace(data=[{"id": 1}])
        hist_table_proxy = Mock()
        hist_table_proxy.select.return_value = hist_q
        hist_table_proxy.insert.return_value = chat_insert_q

        def table_router(name):
            if name == "historial_chat":
                return hist_table_proxy
            if name == "medicos":
                return med_q
            if name == "servicios_medico":
                return serv_q
            raise AssertionError(f"Unexpected table access: {name}")

        db.table.side_effect = table_router
        db.rpc.return_value.execute.return_value = types.SimpleNamespace(
            data={"id": 88, "estado": "pendiente", "medico_id": 7}
        )

        fc_call = types.SimpleNamespace(
            name="agendar_cita",
            args={
                "servicio_id": "17",
                "medico_id": "7",
                "fecha_local": future_day,
                "hora_local": "10:00",
                "motivo": "Control general",
            },
        )
        first_response = types.SimpleNamespace(
            function_calls=[fc_call],
            candidates=[],
            text="",
        )
        second_response = types.SimpleNamespace(
            function_calls=[],
            candidates=[],
            text="Tu cita #88 quedó agendada para las 10:00.",
        )

        fake_client = Mock()
        fake_client.models.generate_content.side_effect = [first_response, second_response]
        servicios_chatbot = dict(self.app_module.SERVICIOS_CHATBOT)
        servicios_chatbot["listar_especialidades_y_medicos"] = lambda: {
            "especialidades": [{"id": 4, "nombre": "Odontología"}],
            "medicos": [{"id": 7, "nombre": "Dr. Jairo", "especialidad": "Odontología"}],
        }
        servicios_chatbot["listar_servicios"] = lambda: [{
            "id": 17, "medico_id": 7, "servicio": "Ortodoncia", "precio": "850.00",
            "medico": "Dr. Jairo", "especialidad": "Odontología",
        }]

        with (
            patch.object(
                self.app_module,
                "autenticar_peticion",
                return_value=({"id": 5, "rol": "paciente", "perfil_id": 9, "nombre": "Ana"}, None),
            ),
            patch.object(self.app_module, "supabase", db),
            patch.object(self.app_module, "SERVICIOS_CHATBOT", servicios_chatbot),
            patch.object(self.bot_module, "get_gemini_client", return_value=fake_client),
            patch.object(self.app_module, "procesar_mensaje_chatbot", wraps=self.bot_module.procesar_mensaje_chatbot) as proc_spy,
        ):
            # Ensure app_module uses our patched bot_module client lookup cleanly
            with patch("backend.chatbot_ai.get_gemini_client", return_value=fake_client):
                response = self.app_module.app.test_client().post(
                    "/api/chat",
                    json={"mensaje": "Sí, confirmar", "usuario_id": 999},
                )

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["respuesta"], "Tu cita #88 quedó agendada para las 10:00.")
        db.rpc.assert_called_once()
        rpc_name, rpc_args = db.rpc.call_args.args
        self.assertEqual(rpc_name, "crear_cita_validada")
        self.assertEqual(rpc_args["p_datos"]["paciente_id"], 9)
        self.assertEqual(rpc_args["p_datos"]["medico_id"], 7)
        self.assertEqual(rpc_args["p_datos"]["servicio_id"], 17)
        self.assertEqual(chat_insert_q.execute.call_count, 1)
        self.assertEqual(hist_table_proxy.insert.call_args.args[0]["usuario_id"], 5)
        self.assertEqual(fake_client.models.generate_content.call_count, 2)
        proc_spy.assert_called_once()

    def test_physician_cannot_book_new_appointment_from_chat_and_invalid_ids_are_rejected(self):
        usuario_medico = {"id": 2, "rol": "medico", "perfil_id": 7}
        tools = {
            fn.__name__: fn
            for fn in self.bot_module.crear_herramientas_usuario(
                usuario_medico,
                {
                    "listar_especialidades_y_medicos": Mock(),
                    "listar_servicios": Mock(),
                    "consultar_disponibilidad": Mock(),
                    "consultar_mis_citas": Mock(),
                    "agendar_cita": Mock(),
                    "cancelar_cita": Mock(),
                    "solicitar_reprogramacion": Mock(),
                },
            )
        }
        res_medico = tools["agendar_cita"](
            servicio_id="1", medico_id="7", fecha_local="2099-10-30",
            hora_local="10:00", motivo="Control",
        )
        self.assertFalse(res_medico["ok"])
        self.assertIn("paciente", res_medico["error"].lower())

        res_bad_id = tools["cancelar_cita"]("abc", "No puedo asistir")
        self.assertFalse(res_bad_id["ok"])
        self.assertIn("entero positivo", res_bad_id["error"])

    def test_quota_timeout_and_network_errors_return_clean_friendly_responses(self):
        usuario = {"id": 5, "rol": "paciente", "perfil_id": 9, "nombre": "Ana"}
        db = Mock()
        db.table.return_value.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value = types.SimpleNamespace(data=[])
        servicios = {
            k: Mock()
            for k in (
                "listar_especialidades_y_medicos",
                "listar_servicios",
                "consultar_disponibilidad",
                "consultar_mis_citas",
                "agendar_cita",
                "cancelar_cita",
                "solicitar_reprogramacion",
            )
        }

        cases = (
            genai_errors.APIError(429, {"error": {"message": "RESOURCE_EXHAUSTED"}}),
            httpx.ReadTimeout("timed out"),
            httpx.ConnectError("network down"),
        )
        for exc in cases:
            with self.subTest(exc=type(exc).__name__):
                client = Mock()
                client.models.generate_content.side_effect = exc
                text = self.bot_module.procesar_mensaje_chatbot(
                    usuario=usuario,
                    mensaje="hola",
                    supabase_client=db,
                    servicios_backend=servicios,
                    client=client,
                )
                self.assertIsInstance(text, str)
                self.assertTrue(len(text) > 10)
                self.assertNotIn("RESOURCE_EXHAUSTED", text)
                self.assertNotIn("timed out", text)
                self.assertNotIn("network down", text)

    def test_503_or_404_falls_back_to_next_available_flash_model(self):
        usuario = {"id": 5, "rol": "paciente", "perfil_id": 9, "nombre": "Ana"}
        db = Mock()
        db.table.return_value.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value = types.SimpleNamespace(data=[])
        servicios = {
            k: Mock()
            for k in (
                "listar_especialidades_y_medicos",
                "listar_servicios",
                "consultar_disponibilidad",
                "consultar_mis_citas",
                "agendar_cita",
                "cancelar_cita",
                "solicitar_reprogramacion",
            )
        }
        client = Mock()
        client.models.generate_content.side_effect = [
            genai_errors.APIError(503, {"error": {"message": "UNAVAILABLE"}}),
            types.SimpleNamespace(function_calls=[], candidates=[], text="Respuesta desde respaldo"),
        ]
        text = self.bot_module.procesar_mensaje_chatbot(
            usuario=usuario,
            mensaje="hola",
            supabase_client=db,
            servicios_backend=servicios,
            client=client,
        )
        self.assertEqual(text, "Respuesta desde respaldo")
        self.assertEqual(client.models.generate_content.call_args_list[0].kwargs["model"], "gemini-2.5-flash")
        self.assertEqual(client.models.generate_content.call_args_list[1].kwargs["model"], "gemini-3.8-flash")


if __name__ == "__main__":
    unittest.main()
