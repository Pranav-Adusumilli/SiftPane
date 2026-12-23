/* Reviewer controls. All changes are scoped to a visible event and revision. */
function createReviewControls(api, toast, escape, current, refresh, workspace) {
  const $ = id => document.getElementById(id);
  const choices = new Map();
  const names = {send_email_reply:"Reply by email", create_github_issue:"Create GitHub issue",
    notify_slack_webhook:"Notify Slack", notify_discord_webhook:"Notify Discord"};
  function options(detail) {
    const ev = detail.event;
    const selected = choices.get(ev.event_id);
    if (ev.status !== "needs_approval") return "";
    return '<div class="action-preview">' + (detail.action_options || []).map(item => {
      const checked = selected ? selected.includes(item.action) : true;
      const destination = item.mode === "simulation" && item.action === "send_email_reply"
        ? item.destination.replace(/^Simulation → /, "") : item.destination;
      return '<label><input type="checkbox" data-action="' + escape(item.action) + '"' +
        (checked ? " checked" : "") + '><span>' + escape(names[item.action] || item.action) + " · " +
        escape(destination) + '</span><strong>' + (item.mode === "live" ? "Live" : "Simulation") +
        '</strong></label>';
    }).join("") + '<small>Only checked actions will run. Simulations send nothing.</small></div>';
  }

  function selectedActions() {
    return Array.from(document.querySelectorAll(".action-preview input:checked"), node => node.dataset.action);
  }

  function queue(detail, readonly) {
    const ev = detail.event, q = detail.queue || {};
    const due = q.due_at ? new Date(q.due_at) : null;
    const status = q.state === "snoozed" && due <= new Date() ? "open" : q.state;
    const summary = [q.owner || "Unassigned",status || "open",due && due.toLocaleString()].filter(Boolean);
    const thread = (detail.thread || []).map(row =>
      '<div class="sub-card"><strong>' + escape(row.subject || row.status) + ' · ' +
      escape(new Date(row.created_at).toLocaleString()) + '</strong><p>' + escape(row.preview) + '</p></div>'
    ).join("");
    const commands = ev.intent === "spam" && ev.status === "processed" ? [["restore","Restore to inbox"]] :
      [["claim","Assign to me"],["release","Unassign"],["open","Reopen"],["waiting","Waiting for reply"],
       ["snoozed","Snooze until due"],["resolved","Resolve"]];
    return (thread ? '<details class="accordion"><summary>Related messages (' + detail.thread.length +
      ')</summary>' + thread + '</details>' : "") +
      (readonly || ["processing","queued"].includes(ev.status) ? "" :
      '<details class="accordion"><summary>' + escape(summary.join(" · ")) + '</summary>' +
      '<p class="helper-hint">' + (commands.length === 1
        ? 'Restore this message if it was marked as spam by mistake.'
        : 'Assign a reviewer or set a reminder. Snooze hides this message from To review until the due time. Find it anytime in All messages.') +
      '</p><form id="queueForm" class="queue-form"><label>Due <input aria-label="Due" id="queueDue" type="datetime-local"></label>' +
      '<select id="queueCommand" aria-label="Queue action">' +
      commands.map(([cmd,label])=>'<option value="'+cmd+'">'+label+'</option>').join("") +
      '</select><button type="submit">Apply</button></form></details>');
  }

  function receipts(detail) {
    return (detail.action_executions || []).filter(r => r.status === "uncertain").map(r =>
      '<form class="queue-form reconcile"><strong>Verify ' + escape(r.action_type) +
      ' with the provider first.</strong><input type="hidden" name="action" value="' + escape(r.action_type) + '">' +
      '<input required name="reference" aria-label="Provider reference" placeholder="Provider reference" maxlength="240">' +
      '<select name="accepted" required aria-label="Verified outcome"><option value="">Choose verified outcome</option>' +
      '<option value="yes">Accepted</option><option value="no">Failed</option></select>' +
      '<button>Record outcome</button></form>').join("");
  }

  function bind(detail) {
    const ev = detail.event;
    document.querySelectorAll(".action-preview input").forEach(control => {
      control.onchange = () => choices.set(ev.event_id, selectedActions());
    });
    document.querySelectorAll(".reconcile").forEach(form => {
      form.onsubmit = async e => {
        e.preventDefault();
        if (current()?.review_version !== ev.review_version) return;
        const data = new FormData(form);
        try {
          await api("/events/" + ev.event_id + "/reconcile", {method:"POST",
            headers:{"Content-Type":"application/json"},body:JSON.stringify({
              action:data.get("action"),receipt:data.get("reference"),accepted:data.get("accepted")==="yes"
            })});
          refresh();
        } catch (error) { toast(error.message,"err"); }
      };
    });
    const form = $("queueForm");
    if (!form) return;
    form.onsubmit = async e => {
      e.preventDefault();
      if (current()?.review_version !== ev.review_version) return;
      const due = $("queueDue").value;
      try {
        await api("/events/" + ev.event_id + "/queue", {method:"POST",
          headers:{"Content-Type":"application/json"},body:JSON.stringify({
            command:$("queueCommand").value, review_version:ev.review_version,
            due_at:due ? new Date(due).toISOString() : null
          })});
        refresh();
      } catch (error) { toast(error.message,"err"); }
    };
  }

  function showReviewerKey(visible) {
    $("reviewerKey").type = visible ? "text" : "password";
    const label = visible ? "Hide" : "Show";
    $("revealReviewerKey").textContent = label;
    $("revealReviewerKey").setAttribute("aria-label", label + " reviewer key");
  }

  function clearReviewerKey() {
    showReviewerKey(false);
    $("reviewerKey").value = "";
    $("reviewerWorkspaceId").value = "";
    $("newReviewer").textContent = "";
    $("reviewerCredentials").hidden = true;
    $("inviteForm").hidden = $("reviewerNameHelp").hidden = false;
  }

  async function copyCredential(field, label) {
    if (!field.value) return;
    try {
      await navigator.clipboard.writeText(field.value);
      toast(label + " copied.", "ok");
    } catch {
      if (!field.value) return;
      field.focus();
      field.select();
      toast("Clipboard unavailable. Select Show if needed, then copy the value manually.", "warn");
    }
  }

  $("copyReviewerId").onclick = () => copyCredential($("reviewerWorkspaceId"), "Workspace ID");
  $("copyReviewerKey").onclick = () => copyCredential($("reviewerKey"), "Reviewer key");
  $("revealReviewerKey").onclick = () => showReviewerKey($("reviewerKey").type === "password");
  $("dismissReviewerKey").onclick = () => {
    clearReviewerKey();
    $("reviewerName").focus();
  };
  window.addEventListener("pagehide", clearReviewerKey);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) showReviewerKey(false);
  });

  async function loadTeam() {
    const id = workspace();
    if (id === "default") return;
    try {
      const members = await api("/team");
      if (id !== workspace()) return;
      $("teamCard").hidden = false;
      $("reviewerCount").textContent = members.length + " active";
      if (!$("reviewerCredentials").hidden && !members.includes($("newReviewer").textContent)) {
        clearReviewerKey();
      }
      $("memberList").replaceChildren();
      for (const name of members) {
        const row = document.createElement("li");
        const person = document.createElement("strong");
        person.textContent = name;
        const button = document.createElement("button");
        button.type = "button";
        button.className = "btn-sm revoke-reviewer";
        button.textContent = "Revoke";
        button.setAttribute("aria-label", "Revoke access for " + name);
        button.onclick = async () => {
          if (id !== workspace() || !confirm("Revoke access for " + name + "? Their key will stop working.")) return;
          button.disabled = true;
          try {
            await api("/team/" + encodeURIComponent(name), {method:"DELETE"});
            if ($("newReviewer").textContent === name) clearReviewerKey();
            toast("Access revoked for " + name + ".", "ok");
            await loadTeam();
          } catch (error) { toast(error.message,"err"); }
          finally { button.disabled = false; }
        };
        row.append(person, button);
        $("memberList").append(row);
      }
    } catch (error) { toast(error.message,"err"); }
  }

  $("inviteForm").onsubmit = async e => {
    e.preventDefault();
    const id = workspace();
    const name = $("reviewerName").value.trim();
    if (!/^[A-Za-z0-9][A-Za-z0-9_. -]{0,47}$/.test(name)) {
      $("reviewerName").focus();
      return toast("Start with a letter or number. Use A–Z, numbers, spaces, dots, hyphens or underscores.", "warn");
    }
    if ($("createReviewerKey").disabled || $("inviteForm").hidden) return;
    $("createReviewerKey").disabled = true;
    try {
      const member = await api("/team", {method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({name})});
      if (workspace() !== id) return;
      $("reviewerName").value = "";
      if ($("viewSettings").hidden) {
        toast("Reviewer created. Revoke and recreate the key in Settings to see a new one.", "warn");
        return;
      }
      $("newReviewer").textContent = member.name;
      $("reviewerWorkspaceId").value = member.workspace_id;
      showReviewerKey(false);
      $("reviewerKey").value = member.key;
      $("inviteForm").hidden = $("reviewerNameHelp").hidden = true;
      $("reviewerCredentials").hidden = false;
      $("reviewerKeyTitle").focus();
      $("reviewerCredentials").scrollIntoView({block: "nearest"});
      await loadTeam();
    } catch (error) { toast(error.message,"err"); }
    finally { $("createReviewerKey").disabled = false; }
  };
  return {options,selectedActions,queue,bind,receipts,loadTeam,clearReviewerKey,copyCredential,reset(){
    choices.clear();
    clearReviewerKey();
    $("reviewerName").value = "";
    $("reviewerCount").textContent = "";
    $("teamCard").hidden = true;
    $("memberList").replaceChildren();
  }};
}
