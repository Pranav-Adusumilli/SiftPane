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
      return '<label><input type="checkbox" data-action="' + escape(item.action) + '"' +
        (checked ? " checked" : "") + '> ' + escape(names[item.action] || item.action) + " · " +
        escape(item.destination) + ' <strong>' + (item.mode === "live" ? "Live" : "Simulation") +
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

  async function loadTeam() {
    const id = workspace();
    $("teamCard").hidden = true;
    if (id === "default") return;
    try {
      const members = await api("/team");
      if (id !== workspace()) return;
      $("teamCard").hidden = false;
      $("memberList").replaceChildren();
      for (const name of members) {
        const button = document.createElement("button");
        button.textContent = "Revoke " + name;
        button.onclick = async () => {
          if (id !== workspace() || !confirm("Revoke reviewer access for " + name + "?")) return;
          try {
            await api("/team/" + encodeURIComponent(name), {method:"DELETE"});
            $("reviewerKey").textContent = "";
            await loadTeam();
          } catch (error) { toast(error.message,"err"); }
        };
        $("memberList").append(button);
      }
    } catch (error) { toast(error.message,"err"); }
  }

  $("inviteForm").onsubmit = async e => {
    e.preventDefault();
    const id = workspace();
    try {
      const member = await api("/team", {method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({name:$("reviewerName").value.trim()})});
      if (workspace() !== id) return;
      $("reviewerKey").textContent = "Save this key now. Workspace " + id + " · " + member.key;
      $("reviewerName").value = "";
      await loadTeam();
    } catch (error) { toast(error.message,"err"); }
  };
  return {options,selectedActions,queue,bind,receipts,loadTeam,reset(){
    choices.clear();
    $("reviewerKey").textContent = "";
    $("teamCard").hidden = true;
    $("memberList").replaceChildren();
  }};
}
