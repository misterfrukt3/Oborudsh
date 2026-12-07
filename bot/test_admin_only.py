import hashlib
import hmac
import json
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import main


class AdminOnlyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        settings = patch.multiple(
            main, DB_PATH=Path(temp.name) / "test.db", BOT_TOKEN="local-test-token",
            DEV_USER_ID=0, ADMIN_ONLY_MODE=True, ADMIN_IDS={2}, SENIOR_ADMIN_IDS={3},
            EXTRA_ADMIN_IDS={4}, ADMIN_CHAT_ID=0, bot=None,
            CATALOG_META={"Test camera": {"cat": "Камеры", "total": 1, "level": "", "numbers": [1]}},
            TOTALS={"Test camera": 1},
        )
        settings.start()
        self.addCleanup(settings.stop)
        main.init_db()
        main.sync_equipment_units()

        with main.db() as connection:
            connection.executemany(
                "INSERT INTO users (id,name,agreed,verified) VALUES (?,?,1,'ok')",
                [(2, "Test admin"), (9, "Test owner")],
            )
            connection.execute("INSERT INTO requests (user_id,items,event) VALUES (9,'[]','Test booking')")

        app = web.Application()
        app.router.add_post("/api/me", main.api_me)
        app.router.add_post("/api/request/action", main.api_req_action)
        app.router.add_post("/api/request/create", main.api_req_create)
        app.router.add_post("/api/626/create", main.api_626_create)
        app.router.add_post("/api/media-trip", main.api_media_trip)
        app.router.add_get("/api/events", main.api_events)
        app.router.add_get("/{path:.*}", main.serve_static)
        self.client = TestClient(TestServer(app))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    def init_data(self, uid):
        data = {"auth_date": str(int(time.time())), "user": json.dumps({"id": uid, "first_name": "Test"})}
        message = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
        secret = hmac.new(b"WebAppData", main.BOT_TOKEN.encode(), hashlib.sha256).digest()
        data["hash"] = hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()
        return urlencode(data)

    async def post(self, path, uid, **body):
        return await self.client.post(f"/api/{path}", json={"initData": self.init_data(uid), **body})

    async def test_only_admins_get_booking_data_and_events(self):
        response = await self.post("me", 9)
        self.assertEqual(response.status, 403)
        self.assertEqual((await response.json())["code"], "admin_only")
        async with self.client.get("/api/events", params={"initData": self.init_data(9)}) as events:
            self.assertEqual(events.status, 403)
        async with self.client.get("/api/events", params={"initData": self.init_data(2)}) as events:
            self.assertEqual(events.status, 200)
            self.assertEqual(await events.content.readline(), b"event: ready\n")
        for admin in (2, 3, 4):
            payload = await (await self.post("me", admin)).json()
            self.assertEqual(payload["requests"][0]["id"], 1)

        with patch.object(main, "ADMIN_ONLY_MODE", False):
            self.assertEqual((await self.post("me", 9)).status, 200)

    async def test_admin_can_approve_and_create_bookings_under_normal_rules(self):
        result = await self.post("request/action", 2, id=1, action="approved")
        self.assertEqual(result.status, 200)
        payload = await result.json()
        self.assertEqual(payload["requests"][0]["status"], "approved")

        today = main.datetime.now(main.MSK).date()
        day = (today + timedelta(days=14 + (1 - today.weekday()) % 7)).isoformat()
        equipment = {"d1": day, "d2": day, "t1": "10:00", "t2": "11:00",
                     "items": [["Test camera", 1]], "event": "New equipment booking"}
        studio = {"day": day, "slot": "10:00–11:00", "goal": "New studio booking"}
        for route, fields in (("request/create", equipment), ("626/create", studio)):
            self.assertEqual((await self.post(route, 9, **fields)).status, 403)
            result = await self.post(route, 2, **fields)
            self.assertEqual(result.status, 200, await result.text())

    async def test_public_page_reflects_mode(self):
        async with self.client.get("/") as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertIn('data-admin-only="1"', await response.text())
        with patch.object(main, "ADMIN_ONLY_MODE", False):
            async with self.client.get("/") as response:
                self.assertIn('data-admin-only="0"', await response.text())
