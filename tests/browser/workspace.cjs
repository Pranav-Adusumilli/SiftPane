// Run via python tests/browser/workspace.py, which provides a fresh offline server.
const { chromium } = require("playwright-core");
const assert = require("node:assert/strict");

async function checkPublicSample(p, origin) {
  const writes = [];
  const track = request => {
    if (!["GET", "HEAD", "OPTIONS"].includes(request.method())) writes.push(request.method());
  };
  p.on("request", track);
  await p.setViewportSize({width:390, height:844});
  await p.goto(origin);
  await p.click(".landing-btn-primary");
  await p.waitForSelector("[data-example=approve]");
  assert.ok(await p.evaluate(() =>
    document.querySelector(".detail-subject").getBoundingClientRect().top >=
    document.querySelector(".topbar").getBoundingClientRect().bottom &&
    document.querySelector("[data-example=approve]").getBoundingClientRect().bottom <= innerHeight
  ));
  assert.ok(await p.locator("#composerTextarea").evaluate(el =>
    getComputedStyle(el).resize === "none" && el.scrollHeight <= el.clientHeight + 1));
  assert.match(await p.innerText(".action-preview"), /Reply by email[\s\S]*Simulation/);
  const evidence = await p.textContent(".evidence");
  assert.match(evidence, /Relevant passage from your knowledge base/);
  assert.doesNotMatch(evidence, /Working together · Working together|Match 0\./i);
  await p.click("[data-example=approve]");
  assert.match(await p.innerText(".example-result"), /The reply was simulated. No email was sent./);
  assert.match(await p.textContent(".example-activity"), /Simulated activity.*Example approved/);
  await p.click("[data-example=reset]");
  assert.equal(await p.locator(".example-activity").count(), 0);
  await p.click("[data-example=reject]");
  assert.match(await p.textContent(".example-activity"), /Example rejected/);
  await p.click("[data-start-demo]");
  await p.waitForSelector("#createWsNameInput");
  await p.setViewportSize({width:1280, height:720});
  await p.reload({waitUntil:"domcontentloaded"});
  await p.waitForSelector("[data-example=approve]");
  await p.click('[data-view="all"]');
  const spam = p.locator(".row-badges").filter({hasText:"Spam"});
  await spam.waitFor();
  assert.equal(await spam.locator(".badge").count(), 1);
  p.off("request", track);
  assert.deepEqual(writes, []);
}

async function checkHostedWidget(browser, origin) {
  const page = await browser.newPage();
  page.setDefaultTimeout(6500);
  const server = require("node:http").createServer((req, res) => {
    if (req.url === "/custom.css") {
      res.writeHead(200, {"Content-Type":"text/css"});
      return require("node:fs").createReadStream("app/ui/widget.css").pipe(res);
    }
    res.writeHead(200, {
      "Content-Type":"text/html",
      "Content-Security-Policy":"default-src 'none'; style-src 'self'; script-src " + origin + "; connect-src " + origin
    });
    res.end('<!doctype html><head><script src="' + origin + '/widget.js" data-css-url="/custom.css"></script></head><body></body>');
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  try {
    await page.route(origin + "/webhooks/intake", route => route.fulfill({
      status:429, body:"Busy", headers:{
        "Access-Control-Allow-Origin":"*", "Access-Control-Expose-Headers":"Retry-After", "Retry-After":"17"
      }
    }));
    await page.goto("http://127.0.0.1:" + server.address().port);
    await page.click("#spTrigger");
    assert.equal(await page.locator("#siftpane-widget-host").evaluate(el => getComputedStyle(el).position), "fixed");
    await page.fill("#spEmail","guest@example.invalid");
    await page.fill("#spSubject","Availability");
    await page.fill("#spBody","Can we talk?");
    await page.click("#spSubmit");
    await page.getByText(/Please wait 17 seconds/).waitFor();
    assert.equal(await page.inputValue("#spBody"), "Can we talk?");
  } finally {
    await page.close();
    server.close();
  }
}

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
    await checkPublicSample(p, url.origin);
    await checkHostedWidget(b, url.origin);
    console.log("Read-only mobile sample, strict host CSS and throttled contact form passed");
    await p.goto(url.href, {waitUntil:"domcontentloaded"});
    await p.locator(".message-row").first().waitFor();
    // Keep the profile alive when its last tab closes.
    const profile = await b.newContext();
    profile.setDefaultTimeout(6500);
    let other = await profile.newPage();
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
    await p.setViewportSize({width:320,height:568});
    assert.ok(await widget.locator("#spPanel").evaluate(panel=>{
      const rect=panel.getBoundingClientRect();
      return rect.left>=0 && rect.right<=window.innerWidth && panel.scrollWidth<=panel.clientWidth;
    }));
    assert.ok(await widget.locator("#spEmail").evaluate(el=>parseFloat(getComputedStyle(el).fontSize)>=16));
    await p.setViewportSize({width:1280,height:720});
    await click("#sandboxIntakeCreateWsBtn");
    await p.fill("#createWsNameInput","Harbor studio");
    await click("#createWsSubmitBtn");
    await p.locator("#enterCreatedWsBtn").waitFor();
    assert.equal(await p.textContent("#createdWorkspaceName"), "Harbor studio");
    assert.equal(await p.getAttribute("#createdWsIdVal","type"), "password");
    assert.equal(await p.getAttribute("#createdWsKeyVal","type"), "password");
    await p.evaluate(() => Object.defineProperty(navigator, "clipboard", {configurable:true, value:undefined}));
    await click("#copyCreatedWsIdBtn");
    await click("#revealWorkspaceId");
    assert.equal(await p.getAttribute("#createdWsIdVal","type"), "text");
    await p.evaluate(() => { delete navigator.clipboard; });
    await click("#revealOwnerKey");
    assert.equal(await p.getAttribute("#createdWsKeyVal","type"), "text");
    const ownerKey = await p.inputValue("#createdWsKeyVal");
    await click("#enterCreatedWsBtn");
    assert.equal(await p.textContent("#workspaceIndicatorLabel"), "Harbor studio");
    assert.ok(!(await p.inputValue("#createdWsKeyVal")));
    assert.equal(await p.getAttribute("#createdWsKeyVal","type"), "password");
    assert.equal(await p.getAttribute("#createdWsIdVal","type"), "password");
    assert.equal(await p.inputValue("#createWsNameInput"), "");
    await p.locator("#viewInbox").waitFor();
    await view("widget");
    await click('[data-open-source="sender"]');
    await p.locator("#senderStatus").filter({hasText:"Simulation only"}).waitFor();
    assert.ok(await p.isDisabled("#senderEnabled"));
    assert.ok(await p.isHidden("#senderLiveStep"));
    await click("#sourcesBack");
    await click('[data-open-source="forms"]');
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
        return route.fulfill({status:429, body:"Busy", headers:{
          "Access-Control-Allow-Origin":"*", "Access-Control-Expose-Headers":"Retry-After", "Retry-After":"12"
        }});
      }
      if (ids.length === 2) {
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
    await site.getByText(/Please wait 12 seconds/).waitFor();
    assert.equal(await site.inputValue("[name=subject]"), "New website quote");
    await site.click("button");
    await site.getByText(/try again/).waitFor();
    await site.click("button");
    await site.getByText(/received your message/).waitFor();
    assert.equal(ids.length, 3);
    assert.ok(ids[0] && new Set(ids).size === 1);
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
    console.log("Three private inquiries, two retries, public demo still has four examples");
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
    const noPersistentLogin = async page => {
      assert.ok(await page.evaluate(() => !Object.keys(localStorage).some(k => k.startsWith("siftpane_ws") || k === "siftpane_workspace")));
    };
    await noPersistentLogin(p);

    // An upgrade must never reuse a previous user's persistent key, even on a reload.
    await other.evaluate(({id,key}) => {
      localStorage.setItem("siftpane_ws_id",id);
      localStorage.setItem("siftpane_ws_key",key);
      localStorage.setItem("siftpane_ws_name","Harbor studio");
      localStorage.setItem("siftpane_theme","dark");
    },{id:workspaceId,key:ownerKey});
    await other.reload({waitUntil:"domcontentloaded"});
    await other.locator(".message-row").first().waitFor();
    assert.equal(await other.textContent("#workspaceIndicatorLabel"),"Public demo");
    await noPersistentLogin(other);
    assert.equal(await other.evaluate(() => localStorage.getItem("siftpane_theme")),"dark");
    for (const invalid of ["not-json",JSON.stringify({id:workspaceId,key:" "})]) {
      await other.evaluate(value => sessionStorage.setItem("siftpane_workspace",value),invalid);
      await other.reload({waitUntil:"domcontentloaded"});
      await other.locator(".message-row").first().waitFor();
      assert.equal(await other.textContent("#workspaceIndicatorLabel"),"Public demo");
      assert.ok(await other.evaluate(() => !sessionStorage.getItem("siftpane_workspace")));
    }

    const reopenInbox = async () => {
      await other.close();
      other = await profile.newPage();
      let sentCredentials = false;
      const checkHeaders = request => {
        if (request.headers()["x-api-key"] || request.headers()["x-workspace-id"]) sentCredentials = true;
      };
      other.on("request",checkHeaders);
      await other.goto(url.origin);
      await other.getByRole("link",{name:"Open inbox",exact:true}).click();
      await other.locator(".message-row").first().waitFor();
      other.off("request",checkHeaders);
      assert.equal(sentCredentials,false);
      assert.equal(await other.textContent("#workspaceIndicatorLabel"),"Public demo");
      assert.doesNotMatch(await other.locator("body").innerText(),/Harbor|Website redesign for our new store/);
    };
    const submitSignIn = async (key,id = workspaceId) => {
      await other.click("#workspaceIndicatorBtn");
      await other.click("#switchWsIdInput");
      await other.fill("#switchWsIdInput",id);
      await other.click("#switchWsKeyInput");
      await other.fill("#switchWsKeyInput",key);
      await other.click("#switchWsForm button[type=submit]");
    };
    const checkSignIn = async (key,expected) => {
      await submitSignIn(key);
      await other.locator("#switchWorkspaceModal").waitFor({state:"hidden",timeout:6500});
      assert.equal(await other.textContent("#workspaceIndicatorLabel"), expected);
      await noPersistentLogin(other);
      await other.reload({waitUntil:"domcontentloaded"});
      await other.locator("#workspaceIndicatorName").filter({hasText:"Harbor studio"}).waitFor({timeout:6500});
      assert.equal(await other.textContent("#workspaceIndicatorLabel"), expected);
      await noPersistentLogin(other);
    };
    // Delay a valid response until after the user has canceled the switch.
    let unblock, started;
    const hold = new Promise(resolve => { unblock = resolve; });
    const checking = new Promise(resolve => { started = resolve; });
    const delayLogin = async route => {
      if (!route.request().headers()["x-api-key"]) return route.continue();
      const response = await route.fetch();
      started();
      await hold;
      await route.fulfill({response});
    };
    await other.route("**/inbox/counts",delayLogin);
    await submitSignIn(ownerKey);
    await checking;
    const canceled = other.waitForEvent("requestfailed",r => r.url().endsWith("/inbox/counts"));
    await other.keyboard.press("Escape");
    unblock();
    await canceled;
    await other.unroute("**/inbox/counts",delayLogin);
    assert.equal(await other.textContent("#workspaceIndicatorLabel"),"Public demo");
    assert.ok(!(await other.inputValue("#switchWsKeyInput")));
    await checkSignIn(ownerKey,"Harbor studio");
    await submitSignIn("invalid-key");
    await other.getByText("Check your workspace ID and access key.").waitFor();
    assert.ok(!(await other.inputValue("#switchWsKeyInput")));
    assert.equal(await other.textContent("#workspaceIndicatorLabel"),"Harbor studio");
    await other.click("#switchWsCloseBtn");
    // A new page opened by the private tab can inherit its sessionStorage.
    const newTab = other.waitForEvent("popup");
    await other.evaluate(() => { window.open("/app","_blank"); });
    const popup = await newTab;
    await popup.locator(".message-row").first().waitFor();
    assert.equal(await popup.textContent("#workspaceIndicatorLabel"),"Public demo");
    await popup.close();
    assert.equal(await other.textContent("#workspaceIndicatorLabel"),"Harbor studio");

    // Switch directly between owners while the first workspace has a pending read.
    const second = await (await profile.request.post(new URL("/workspaces",url).href,
      {data:{name:"Second studio"}})).json();
    await other.fill("#composerTextarea","Unsent private reply");
    await other.click('[data-view="kb"]');
    await other.locator("#kbActiveFilename").filter({hasText:/shipping and returns/i}).waitFor();
    await other.click('[data-view="settings"]');
    await other.locator("#settingsActiveProvider").filter({hasText:"Standard"}).waitFor();
    await other.click("[data-mode=external]");
    await other.fill("#sApiKey","unsaved-test-value");
    let reads = 0;
    await other.route("**/knowledge-base/docs",route => {
      reads++;
      return route.fulfill({status:503,json:{detail:"Temporary outage"}});
    });
    await other.click('[data-view="kb"]');
    await other.getByText(/Waking SiftPane/).waitFor();
    await submitSignIn(second.api_key,second.workspace_id);
    await other.locator("#workspaceIndicatorName").filter({hasText:"Second studio"}).waitFor();
    assert.ok(!(await other.inputValue("#sApiKey")));
    assert.ok(!(await other.inputValue("#kbEditorTextarea")));
    assert.doesNotMatch(await other.locator("body").textContent(),
      /Harbor studio|Website inquiry for Harbor|Unsent private reply|Shipping and returns/i);
    await other.waitForTimeout(1650);
    assert.equal(reads,1,"A previous workspace request was retried after switching");
    await other.unroute("**/knowledge-base/docs");
    console.log("Switching owners clears drafts, provider keys, documents and pending retries");
    await reopenInbox();
    await checkSignIn(reviewerKey,"Harbor studio · Reviewer");
    await other.locator(".message-row").first().waitFor({timeout:6500});
    for (const panel of ["kb", "widget", "settings"]) {
      assert.ok(await other.locator('[data-view="' + panel + '"]').isHidden());
    }
    await other.setViewportSize({width:320,height:568});
    assert.ok(await other.locator("#workspaceIndicatorRole").isVisible());
    assert.ok(await other.locator("#searchInput").evaluate(el=>{
      const style=getComputedStyle(el);
      return el.clientWidth-parseFloat(style.paddingLeft)-parseFloat(style.paddingRight)>=60;
    }), "Reviewer name and role must leave room for Search");
    await other.setViewportSize({width:1280,height:720});
    const headers = {"X-Workspace-Id":workspaceId,"X-API-Key":reviewerKey};
    const getAsReviewer = path => other.request.get(new URL(path,url).href,{headers});
    assert.equal((await getAsReviewer("/metrics")).status(),200);
    for (const path of ["/team", "/settings/runtime", "/connectors", "/knowledge-base/docs"]) {
      assert.equal((await getAsReviewer(path)).status(),403);
    }
    await reopenInbox();
    console.log("Private access survives refresh only. New tabs and Open inbox use the public demo.");
    await checkSignIn(reviewerKey,"Harbor studio · Reviewer");
    await other.locator("#sseStatusText").filter({hasText:"Connected"}).waitFor();
    await other.locator(".message-row").filter({hasText:subject}).first().waitFor();
    p.once("dialog", dialog => dialog.accept());
    await click("#memberList .revoke-reviewer");
    await p.locator("#memberList li").waitFor({state:"detached"});
    assert.equal((await getAsReviewer("/inbox/counts")).status(),401);
    await other.locator("#workspaceIndicatorLabel").filter({hasText:"Public demo"}).waitFor({timeout:10000});
    assert.ok(await other.evaluate(() => !sessionStorage.getItem("siftpane_workspace")));
    assert.doesNotMatch(await other.locator("body").textContent(),/Website inquiry for Harbor/);
    console.log("Reviewer sign-in, role limits, one-time key and revocation passed");

    await click("#workspaceIndicatorBtn");
    await click("#switchToSandboxBtn");
    assert.equal(await p.textContent("#workspaceIndicatorLabel"), "Public demo");
    assert.ok(await p.evaluate(() => !sessionStorage.getItem("siftpane_workspace")));
    await view("all");
    await p.locator(".message-row").nth(3).waitFor();
    assert.equal(await p.locator(".message-row").count(), 4);
    assert.doesNotMatch(await p.locator("body").textContent(), /Website inquiry for Harbor/);
    assert.equal(await p.inputValue("#ghSecretInput"), "");
    assert.deepEqual(errors, []);
    console.log("Returned to the example inbox");
  } finally {
    await b.close();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
