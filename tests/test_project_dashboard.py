"""Run against the production dashboard bundle after npm run build."""
import asyncio
import mimetypes
from pathlib import Path
from urllib.parse import urlparse

import pytest

import studio_captions

DIST = Path(__file__).resolve().parents[1] / "dashboard" / "dist"


@pytest.mark.skipif(not (DIST / "index.html").exists(), reason="build the dashboard before the browser test")
@pytest.mark.parametrize("scenario", ["switch_during_edit", "leave_while_opening", "remove_during_poll", "two_edits"])
def test_project_navigation_with_pending_response(scenario):
    asyncio.run(_navigate(scenario))


async def _navigate(scenario):
    api = pytest.importorskip("playwright.async_api")
    began, finish = asyncio.Event(), asyncio.Event()
    editing, edited = asyncio.Event(), asyncio.Event()
    projects = [
        {"id": key, "title": title, "status": "completed", "activity": 1, "seconds": 86400,
         "bytes": 500, "shorts": 1, "longs": 0}
        for key, title in [("alpha", "Erstes Video"), ("beta", "Zweites Video")]
    ]

    async def route(request):
        url = urlparse(request.request.url)
        path = url.path
        if url.hostname != "dashboard.local" or path.startswith("/videos/"):
            return await request.abort()
        if path == "/api/projects":
            return await request.fulfill(json={"projects": projects, "now": 1})
        if path == "/api/projects/alpha/open" and scenario == "leave_while_opening":
            began.set()
            await finish.wait()
        if path.endswith("/shorts"):
            began.set()
            await finish.wait()
            return await request.fulfill(status=404, json={"detail": "Project not found"})
        if path == "/api/projects/alpha/remove":
            projects.pop(0)
            return await request.fulfill(json={"success": True})
        if path == "/api/clip/remove-layer":
            began.set()
            await finish.wait()
            return await request.fulfill(json={"new_video_url": "/videos/alpha/removed.mp4"})
        if path == "/api/edit":
            editing.set()
            await edited.wait()
            return await request.fulfill(json={"new_video_url": "/videos/alpha/latest.mp4"})
        if path.startswith(("/api/status/", "/api/projects/")):
            key = path.split("/")[3]
            clip = {"video_url": f"/videos/{key}/test.mp4", "layers": {"subtitle": True},
                    "video_title_for_youtube_short": key, "start": 0, "end": 17, "duration": 17}
            if scenario == "remove_during_poll":
                clip["video_type"] = "long"
            if edited.is_set():
                clip.update(video_url="/videos/alpha/latest.mp4", layers={"subtitle": False})
            return await request.fulfill(json={"job_id": key, "result": {"clips": [clip]}, "status": "completed"})
        location = (DIST / (path.lstrip("/") or "index.html")).resolve()
        if location.is_relative_to(DIST) and location.is_file():
            mime = "application/javascript" if location.suffix == ".js" else mimetypes.guess_type(location)[0]
            return await request.fulfill(path=location, content_type=mime)
        await request.abort()

    async with api.async_playwright() as pw:
        try:
            browser = await studio_captions._launch(pw)
        except studio_captions.BrowserUnavailable as exc:
            pytest.skip(str(exc))
        async with browser:
            page = await browser.new_page(reduced_motion="reduce")
            page.set_default_timeout(6000)
            await page.route("**/*", route)
            await page.goto("http://dashboard.local/#app")
            library = page.get_by_role("button", name="Meine Projekte", exact=True)
            await library.click()
            await page.get_by_role("article").filter(has_text="Erstes Video").get_by_text("Weiterbearbeiten").click()
            if scenario == "leave_while_opening":
                await asyncio.wait_for(began.wait(), timeout=5)
                await page.get_by_role("button", name="Clip Generator", exact=True).click()
                async with page.expect_response("**/api/projects/alpha/open"):
                    finish.set()
                await page.wait_for_load_state("networkidle")
                assert await page.get_by_text("Create Viral Videos", exact=True).is_visible()
                assert not await page.evaluate("() => JSON.parse(localStorage.openshorts_session || '{}').jobId")
                return
            if scenario == "remove_during_poll":
                await asyncio.wait_for(began.wait(), timeout=5)
                await library.click()
                await page.get_by_role("article").filter(has_text="Erstes Video").get_by_title("Projekt löschen").click()
                await page.get_by_role("dialog").get_by_text("Projekt löschen", exact=True).click()
                try:
                    await page.get_by_text("Projekt gelöscht.", exact=True).wait_for(timeout=2500)
                    assert not await page.evaluate("() => JSON.parse(localStorage.openshorts_session || '{}').jobId")
                    assert await page.get_by_role("button", name="Neues Projekt", exact=True).is_enabled()
                finally:
                    finish.set()
                return
            await page.get_by_title("Remove subtitles from this clip").click()
            await asyncio.wait_for(began.wait(), timeout=5)
            if scenario == "two_edits":
                await page.evaluate("() => localStorage.setItem('gemini_key', 'offline-test')")
                await page.get_by_role("button", name="Auto Edit", exact=True).click()
                await asyncio.wait_for(editing.wait(), timeout=5)
                finish.set()
                await page.locator("video[src='/videos/alpha/removed.mp4']").wait_for(state="attached")
                edited.set()
                await page.locator("video[src='/videos/alpha/latest.mp4']").wait_for(state="attached")
                assert await page.get_by_title("Remove subtitles from this clip").count() == 0
                return
            await library.click()
            await page.get_by_role("article").filter(has_text="Zweites Video").get_by_text("Weiterbearbeiten").click()
            await page.wait_for_function("() => JSON.parse(localStorage.openshorts_session || '{}').jobId === 'beta'")
            async with page.expect_response("**/api/clip/remove-layer"):
                finish.set()
            await page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
            session = await page.evaluate("() => JSON.parse(localStorage.openshorts_session)")
            assert session["results"]["clips"][0]["video_url"] == "/videos/beta/test.mp4"
            assert await page.locator("video[src='/videos/beta/test.mp4']").count() == 1
