// Run via python tests/browser/workspace.py, which provides a fresh offline server.
const { chromium } = require("playwright-core");
const assert = require("node:assert/strict");

(async () => {
  const url = new URL(process.argv[2]);
  assert.equal(url.hostname, "127.0.0.1");
  const b = await chromium.launch({headless:true});
  try {
    const p = await b.newPage();
    const errors = [];
    p.on("pageerror", e => errors.push(e.message));
    p.setDefaultTimeout(6500);
    const click = selector => p.locator(selector).click();
    const view = name => click('[data-view="' + name + '"]');
    await p.goto(url.href, {waitUntil:"domcontentloaded"});
    await p.locator(".message-row").first().waitFor();
    const other = await b.newPage();
    await other.goto(p.url(), {waitUntil:"domcontentloaded"});
    await other.locator(".message-row").first().waitFor();
    const publicCount = async () => (await (await other.request.get(new URL("/inbox/counts",other.url()).href)).json()).total_events;
    assert.equal(await publicCount(), 4);
    await view("widget");
    await click('[data-open-source="samples"]');
    await click('[data-preset="bug"]');
    assert.match(await p.innerText("#sampleSubject"), /URGENT/);
    await click("#sourcesBack");
    await click('[data-open-source="forms"]');
    const widget = p.frameLocator("#widgetPreviewFrame");
    await widget.locator("#spSubmit").waitFor();
    assert.ok(await widget.locator("#spSubmit").isDisabled());
    await click("#sandboxIntakeCreateWsBtn");
    await p.fill("#createWsNameInput","Harbor studio");
    await click("#createWsSubmitBtn");
    await p.locator("#enterCreatedWsBtn").waitFor();
    const ownerKey = await p.inputValue("#createdWsKeyVal");
    await click("#enterCreatedWsBtn");
    assert.equal(await p.textContent("#workspaceIndicatorLabel"), "Harbor studio");
    assert.equal(await p.inputValue("#createdWsKeyVal"), "");
    await p.waitForFunction(() => document.querySelector("#widgetPreviewFrame").src.includes("workspace_id="));
    await widget.locator('#spSubmit:enabled').waitFor();
    console.log("Private workspace opened with its own form");
    const subject = "Website inquiry for Harbor";
    await p.locator("#widgetPreviewFrame").scrollIntoViewIfNeeded();
    await widget.locator("#spName").fill("Casey");
    await widget.locator("#spEmail").fill("casey@example.invalid");
    await widget.locator("#spSubject").fill(subject);
    await widget.locator("#spBody").fill("Please send a quote for our store redesign. Our budget is $20k.");
    await widget.locator("#spSubmit").click();
    await widget.locator("#spStatus.ok").waitFor();
    await click('[data-forms-tab="webhook"]');
    assert.match(await p.innerText("#widgetEmbedCode"), /function onFormSubmit/);
    await click('[data-forms-tab="html"]');
    const formCode = await p.innerText("#widgetEmbedCode");
    assert.doesNotMatch(formCode, /sp_live_/);

    // Load a copy of the installation code on a different origin, without any workspace key.
    const site = await b.newPage();
    site.setDefaultTimeout(6500);
    const server = require("node:http").createServer((req, res) => {
      res.writeHead(200, {"Content-Type": "text/html; charset=utf-8"});
      res.end(formCode);
    });
    await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
    try {
      await site.goto("http://127.0.0.1:" + server.address().port + "/contact");
    } finally {
      server.close();
    }
    const ids = [];
    await site.route("**/w/*/intake", async route => {
      const req = route.request();
      if (req.method() !== "POST") return route.continue();
      assert.equal(req.headers()["x-api-key"], undefined);
      ids.push(req.postDataJSON().external_id);
      if (ids.length === 1) {
        // The server accepted the message, but the client never received the response.
        const result = await route.fetch();
        assert.ok(result.ok());
        return route.abort();
      }
      return route.continue();
    });
    await site.fill("[name=name]", "Robin");
    await site.fill("[name=email]", "robin@example.invalid");
    await site.fill("[name=subject]", "New website quote");
    await site.fill("[name=body]", "Please send me a quote for the new website.");
    await site.click("button");
    await site.getByText(/try again/).waitFor();
    await site.click("button");
    await site.getByText(/received your message/).waitFor();
    assert.equal(ids.length, 2);
    assert.ok(ids[0] && ids[1] === ids[0]);
    await site.close();
    await click("#formsSendTestBtn");
    await view("all");
    await p.locator(".message-row").filter({hasText:subject}).waitFor();
    await p.locator(".message-row").filter({hasText:"Website redesign for our new store"}).waitFor();
    await p.locator(".message-row").filter({hasText:"New website quote"}).waitFor();
    assert.equal(await p.locator(".message-row").count(), 3);
    await other.reload({waitUntil:"domcontentloaded"});
    await other.locator(".message-row").first().waitFor();
    assert.equal(await publicCount(),4);
    assert.doesNotMatch(await other.locator("body").innerText(), /Harbor|Website redesign for our new store/);
    console.log("Three private inquiries, one retry, public demo still has four examples");
    await view("widget");
    await click('[data-open-source="github"]');
    await click("#ghGenerateSecretBtn");
    assert.match(await p.inputValue("#ghSecretInput"), /^[a-f0-9]{32}$/i);
    await click("#sourcesBack");
    await click('[data-open-source="gmail"]');
    assert.ok(await p.locator("#gmSyncBtn").isDisabled());
    await view("kb");
    await click("#kbNewDocBtn");
    await p.fill("#kbNewFilename","Shipping and returns");
    await p.fill("#kbNewContent","Most packages arrive in three working days.");
    await click("#kbNewForm button[type=submit]");
    await p.locator("#kbActiveFilename").filter({hasText:/shipping and returns/i}).waitFor();
    assert.match(await p.inputValue("#kbEditorTextarea"), /three working days/);
    console.log("Document created and opened");
    await view("analytics");
    await click("#analyticsRunEvalBtn");
    await p.locator("#qualityResult strong").waitFor({timeout:10000});
    assert.match(await p.innerText("#qualityResult strong"), /^30 of 30 examples/);
    await view("settings");
    await p.locator("#saveSettingsBtn:enabled").waitFor({state:"attached"});
    assert.equal(await p.innerText("#settingsActiveProvider"), "In use · Standard");
    assert.equal(await p.innerText("[data-mode=local]"), "Standard");
    await click("[data-mode=external]");
    await p.selectOption("#sPreset","groq");
    await p.fill("#sApiKey","dummy-test-key");
    let request;
    await p.route("**/settings/runtime/test", route => {
      request = route.request().postDataJSON();
      return route.fulfill({json:{ok:true}});
    });
    await click("#testConnectionBtn");
    await p.locator("#settingsTestBanner.ok").waitFor();
    assert.equal(request.llm_base_url,"https://api.groq.com/openai/v1");
    assert.equal(request.llm_api_key,"dummy-test-key");
    await click("[data-mode=local]");
    assert.equal(await p.inputValue("#sApiKey"),"");
    await p.locator("#localHelp").waitFor();
    console.log("Provider setup with mocked external test, Standard mode selected");

    // Reviewer credentials are shown once to the owner and only authorize the review workflow.
    await p.fill("#reviewerName","Alex Lane");
    await click("#createReviewerKey");
    await p.locator("#reviewerCredentials").waitFor();
    const workspaceId = await p.inputValue("#reviewerWorkspaceId");
    const reviewerKey = await p.inputValue("#reviewerKey");
    assert.ok(workspaceId.startsWith("ws_") && reviewerKey.startsWith("sp_review_"));
    assert.equal(await p.getAttribute("#reviewerKey","type"), "password");
    assert.ok(!((await p.innerText("#teamCard")).includes(reviewerKey)));
    // Keep the test credentials off the system clipboard.
    await p.evaluate(() => Object.defineProperty(navigator, "clipboard", {
      configurable: true, value: { async writeText(value) { window.testCopy = value; } }
    }));
    await click("#copyReviewerId");
    assert.ok(await p.evaluate(() => window.testCopy) === workspaceId);
    await click("#copyReviewerKey");
    assert.ok(await p.evaluate(() => window.testCopy) === reviewerKey);
    await p.evaluate(() => { delete window.testCopy; });
    assert.equal(await p.getAttribute("#reviewerKey","type"), "password");
    await click("#revealReviewerKey");
    assert.equal(await p.getAttribute("#reviewerKey","type"), "text");
    await click("#revealReviewerKey");
    await p.setViewportSize({width:360,height:800});
    assert.ok(await p.locator("#reviewerCredentials").evaluate(el => el.scrollWidth <= el.clientWidth));
    await p.setViewportSize({width:1280,height:800});
    await click("#dismissReviewerKey");
    assert.ok(!(await p.inputValue("#reviewerKey")));
    const checkSignIn = async (key,expected) => {
      await other.click("#workspaceIndicatorBtn");
      await other.click("#switchWsIdInput");
      await other.fill("#switchWsIdInput",workspaceId);
      await other.click("#switchWsKeyInput");
      await other.fill("#switchWsKeyInput",key);
      await other.click("#switchWsForm button[type=submit]");
      await other.locator("#switchWorkspaceModal").waitFor({state:"hidden",timeout:6500});
      assert.equal(await other.textContent("#workspaceIndicatorLabel"), expected);
      assert.equal(await other.evaluate(() => localStorage.getItem("siftpane_ws_name")), "Harbor studio");

      // Restore a session from the build that stored the workspace ID as its display name.
      await other.evaluate(id => localStorage.setItem("siftpane_ws_name",id),workspaceId);
      await other.reload({waitUntil:"domcontentloaded"});
      await other.locator("#workspaceIndicatorName").filter({hasText:"Harbor studio"}).waitFor({timeout:6500});
      assert.equal(await other.textContent("#workspaceIndicatorLabel"), expected);
      assert.equal(await other.evaluate(() => localStorage.getItem("siftpane_ws_name")), "Harbor studio");
    };
    await checkSignIn(ownerKey,"Harbor studio");
    await checkSignIn(reviewerKey,"Harbor studio · Reviewer");
    await other.locator(".message-row").first().waitFor({timeout:6500});
    for (const panel of ["kb", "widget", "settings"]) {
      assert.ok(await other.locator('[data-view="' + panel + '"]').isHidden());
    }
    const headers = {"X-Workspace-Id":workspaceId,"X-API-Key":reviewerKey};
    const getAsReviewer = path => other.request.get(new URL(path,url).href,{headers});
    assert.equal((await getAsReviewer("/metrics")).status(),200);
    for (const path of ["/team", "/settings/runtime", "/connectors", "/knowledge-base/docs"]) {
      assert.equal((await getAsReviewer(path)).status(),403);
    }
    p.once("dialog", dialog => dialog.accept());
    await click("#memberList .revoke-reviewer");
    await p.locator("#memberList li").waitFor({state:"detached"});
    assert.equal((await getAsReviewer("/inbox/counts")).status(),401);
    console.log("Reviewer sign-in, role limits, one-time key and revocation passed");

    await click("#workspaceIndicatorBtn");
    await click("#switchToSandboxBtn");
    assert.equal(await p.textContent("#workspaceIndicatorLabel"), "Public demo");
    await view("all");
    await p.locator(".message-row").first().waitFor();
    assert.equal(await p.locator(".message-row").count(), 4);
    assert.doesNotMatch(await p.locator("body").textContent(), /Website inquiry for Harbor/);
    assert.equal(await p.inputValue("#ghSecretInput"), "");
    assert.deepEqual(errors, []);
    console.log("Returned to the example inbox");
  } finally {
    await b.close();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
