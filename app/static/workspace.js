const $ = id => document.getElementById(id);
const node = (tag, text = "", cls = "") => {
  const element = document.createElement(tag);
  element.textContent = text;
  if (cls) element.className = cls;
  return element;
};
const selected = new Set();
const labels = {extracting:"추출 중", review:"검토 대기", indexing:"색인 중", ready:"검색 가능", failed:"처리 실패"};
let reports = [], draft = null, session = null, chatting = false, reviewing = false;
let deleting = false, retryDelete = null, selectionLost = false;

function status(id, message, error = false) {
  $(id).textContent = message;
  $(id).dataset.error = error;
}

async function api(path, options) {
  const response = await fetch("/api" + path, options);
  if (response.status === 204) return null;
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error?.message || "요청을 처리하지 못했습니다.");
    error.code = data.error?.code;
    throw error;
  }
  return data;
}

function post(path, data) {
  return api(path, { method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(data) });
}

const chosen = () => reports.filter(r => selected.has(r.report_id));
const reportUrl = id => "/reports/" + encodeURIComponent(id);

function controls() {
  const entries = chosen();
  $("use-all").hidden = !selectionLost;
  $("scope-status").textContent = selectionLost ? "보고서 다시 선택 필요" : entries.length ? "선택 문서 " + entries.length + "편" : "확정 문서 전체";
  $("summarize").disabled = chatting || entries.length !== 1;
  $("compare").disabled = chatting || entries.length !== 2 || entries.some(r => !r.report_period)
    || entries[0].report_period === entries[1].report_period;
  $("new-chat").disabled = chatting;
  $("chat-form").querySelector("button").disabled = chatting || selectionLost;
  $("question").disabled = chatting;
}

function pdfLink(source, title) {
  const link = node("a", title);
  const revision = source.revision ?? source.active_revision;
  link.href = "/api" + reportUrl(source.report_id) + "/pdf"
    + (revision ? "?revision=" + encodeURIComponent(revision) : "")
    + (source.page ? "#page=" + encodeURIComponent(source.page) : "");
  link.target = "_blank";
  link.rel = "noopener";
  return link;
}

function renderLibrary() {
  const items = reports.map(report => {
    const item = node("li", "", "report-card");
    const title = report.title || "등록 중인 보고서";
    if (report.active_revision) {
      const checkbox = node("input");
      checkbox.type = "checkbox";
      checkbox.checked = selected.has(report.report_id);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) {
          selectionLost = false;
          selected.add(report.report_id);
        }
        else selected.delete(report.report_id);
        controls();
      });
      const label = node("label");
      label.append(checkbox, document.createTextNode(title));
      item.append(label);
    } else item.append(node("h3", title));
    item.append(node("small", [report.report_period || "기간 미확정", labels[report.state] || report.state,
      report.active_revision ? "v" + report.active_revision : null].filter(Boolean).join(" · "), "muted"));
    const actions = node("div", "", "source-actions");
    if (report.draft_revision) {
      const button = node("button", "초안 검토", "quiet");
      button.addEventListener("click", () => openReview(report.report_id));
      actions.append(button);
    }
    if (report.active_revision) actions.append(pdfLink(report, "PDF 열기"));
    const remove = node("button", "삭제", "quiet danger");
    remove.type = "button";
    remove.setAttribute("aria-label", title + " 삭제");
    remove.disabled = deleting || ["extracting", "indexing"].includes(report.state);
    remove.addEventListener("click", () => {
      if (window.confirm('"' + title + '" 보고서를 삭제할까요? 앱에 등록된 PDF와 분석 데이터가 삭제됩니다.')) {
        deleteReport(report);
      }
    });
    actions.append(remove);
    item.append(actions);
    return item;
  });
  $("reports").replaceChildren(...items);
  status("library-status", items.length ? "" : "등록한 보고서가 없습니다.");
  controls();
}

async function refresh() {
  try {
    reports = (await api("/reports")).items;
    const active = new Set(reports.filter(r => r.active_revision).map(r => r.report_id));
    const hadSelection = selected.size > 0;
    for (const id of selected) if (!active.has(id)) selected.delete(id);
    if (hadSelection && !selected.size) selectionLost = true;
    renderLibrary();
  } catch (error) {
    status("library-status", error.message, true);
  }
}

async function deleteReport(report) {
  if (deleting) return;
  deleting = true;
  retryDelete = null;
  $("retry-delete").hidden = true;
  renderLibrary();
  status("library-status", "보고서를 삭제하는 중입니다.");
  let error = null;
  try {
    await api(reportUrl(report.report_id), { method: "DELETE" });
    if (draft?.report_id === report.report_id) {
      draft = null;
      $("review").hidden = true;
      $("confirm-report").disabled = true;
    }
  } catch (failure) {
    error = failure;
    if (!error.code || error.code === "STORAGE_UNAVAILABLE") {
      retryDelete = report;
      $("retry-delete").hidden = false;
    }
  } finally {
    deleting = false;
    await refresh();
    status("library-status", error?.message || "보고서를 삭제했습니다.", Boolean(error));
  }
}

$("retry-delete").addEventListener("click", () => { if (retryDelete) deleteReport(retryDelete); });
$("use-all").addEventListener("click", () => {
  selectionLost = false;
  controls();
});

async function waitForJob(id, statusId, pending) {
  for (let attempt = 0; attempt < 180; attempt += 1) {
    const job = await api("/jobs/" + encodeURIComponent(id));
    if (job.state === "completed") return;
    if (job.state === "failed") throw new Error(job.error?.message || "문서 처리 작업에 실패했습니다.");
    status(statusId, pending + (job.state === "running" ? " · 처리 중" : " · 대기 중"));
    await new Promise(resolve => window.setTimeout(resolve, 800));
  }
  throw new Error("아직 처리 중입니다. 보고서 목록을 새로고침해 상태를 확인하세요.");
}

function table(headers, rows) {
  const element = node("table");
  const header = element.createTHead().insertRow();
  for (const label of headers) {
    const th = node("th", label);
    th.scope = "col";
    header.append(th);
  }
  const body = element.createTBody();
  for (const values of rows) {
    const row = body.insertRow();
    for (const value of values) row.insertCell().textContent = value ?? "—";
  }
  return element;
}

async function openReview(id) {
  if (reviewing) return;
  reviewing = true;
  draft = null;
  $("review").hidden = false;
  $("confirm-report").disabled = true;
  $("review-meta").textContent = "";
  $("review-sample").replaceChildren();
  status("review-status", "추출 초안을 읽는 중입니다.");
  try {
    draft = await api(reportUrl(id) + "?view=draft");
    const doc = draft.document;
    $("review-meta").textContent = [draft.title, "PDF " + doc.page_count + "쪽", "초안 v" + draft.draft_revision].join(" · ");
    const cells = doc.cells.filter(c => c.metric_key && c.column_role === "current").slice(0, 10);
    if (cells.length) {
      const sample = node("details");
      sample.append(node("summary", "당기 표 셀 표본 보기"), table(["쪽", "지표", "열", "표시값"],
        cells.map(c => [c.page, c.row_label, c.column_label, c.display_value])));
      $("review-sample").append(sample);
    }
    status("review-status", "확정하면 검색과 분석에 사용할 수 있습니다.");
  } catch (error) {
    status("review-status", error.message, true);
  } finally {
    reviewing = false;
    $("confirm-report").disabled = !draft;
  }
}

$("upload-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector("button");
  button.disabled = true;
  status("upload-status", "PDF를 등록하는 중입니다.");
  try {
    const data = await api("/reports", {method:"POST", body:new FormData(form)});
    if (data.job_id) await waitForJob(data.job_id, "upload-status", "PDF 추출");
    await refresh();
    const report = reports.find(r => r.report_id === data.report_id);
    if (report?.draft_revision) await openReview(report.report_id);
    else if (report?.active_revision) {
      selectionLost = false;
      selected.add(report.report_id);
      renderLibrary();
    }
    status("upload-status", data.duplicate ? "이미 등록된 PDF입니다. 기존 문서를 열었습니다." : "등록 완료. 추출 초안을 확인하세요.");
    form.reset();
  } catch (error) {
    status("upload-status", error.message, true);
    await refresh();
  } finally {
    button.disabled = false;
  }
});

$("confirm-report").addEventListener("click", async () => {
  if (!draft || reviewing) return;
  reviewing = true;
  const report = draft;
  $("confirm-report").disabled = true;
  status("review-status", "색인을 준비하는 중입니다.");
  try {
    const data = await post(reportUrl(report.report_id) + "/confirm", {
      base_revision: report.base_revision, draft_revision: report.draft_revision,
    });
    await waitForJob(data.job_id, "review-status", "확정 및 색인");
    await refresh();
    if (reports.some(r => r.report_id === report.report_id && r.active_revision)) {
      selectionLost = false;
      selected.add(report.report_id);
      renderLibrary();
    }
    draft = null;
    $("review").hidden = true;
    status("upload-status", "색인 완료. 보고서를 검색하고 분석할 수 있습니다.");
  } catch (error) {
    status("review-status", error.message, true);
    if (error.code === "REVISION_CONFLICT") draft = null;
    await refresh();
  } finally {
    reviewing = false;
    $("confirm-report").disabled = !draft;
  }
});

$("refresh").addEventListener("click", refresh);
$("close-review").addEventListener("click", () => { $("review").hidden = true; });
for (const mode of ["chat", "search"]) {
  $("show-" + mode).addEventListener("click", () => {
    for (const other of ["chat", "search"]) {
      $(other + "-panel").hidden = other !== mode;
      $("show-" + other).setAttribute("aria-pressed", String(other === mode));
    }
  });
}

function sourceCard(source, summary, onDetail) {
  const card = node("details", "", "source-card");
  card.append(node("summary", summary));
  if (source.excerpt) card.append(node("p", source.excerpt));
  if (source.table_cells?.length) {
    card.append(table(["행", "열", "단위", "원시값", "표시값"], source.table_cells.map(c => [
      c.row_label, c.column_label, c.unit, c.raw_value, c.display_value,
    ])));
  }
  const actions = node("div", "", "source-actions");
  actions.append(pdfLink(source, "원문 PDF 열기"));
  if (onDetail) {
    const button = node("button", "대화에서 원문 확인", "quiet");
    button.addEventListener("click", onDetail);
    actions.append(button);
  }
  card.append(actions);
  return card;
}

$("search-form").addEventListener("submit", async event => {
  event.preventDefault();
  const query = $("search-query").value.trim();
  if (!query) return;
  if (selectionLost) {
    status("search-status", "보고서를 다시 선택하거나 전체 문서로 전환해 주세요.", true);
    return;
  }
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  $("search-results").replaceChildren();
  status("search-status", "보고서에서 근거를 찾는 중입니다.");
  try {
    const result = await post("/search", {query, report_ids:selected.size ? [...selected] : null, limit:8});
    const ranked = new Map(result.reports.map(r => [r.report_id, r]));
    for (const hit of result.pages) {
      const report = ranked.get(hit.report_id);
      $("search-results").append(sourceCard(hit, [report?.title || "보고서", hit.page + "쪽", "v" + hit.revision].join(" · ")));
    }
    const mode = result.search_mode === "hybrid" ? "키워드 + 의미 검색" : "키워드 검색";
    status("search-status", result.pages.length ? result.pages.length + "개 페이지 · " + mode : "일치하는 보고서 근거가 없습니다.");
  } catch (error) {
    status("search-status", error.message, true);
  } finally {
    button.disabled = false;
  }
});

function appendInline(parent, text, cards) {
  let position = 0;
  for (const match of text.matchAll(/\[(\d+)\]|\*\*([^*\n]+)\*\*/g)) {
    parent.append(document.createTextNode(text.slice(position, match.index)));
    const card = cards[Number(match[1]) - 1];
    if (match[2]) parent.append(node("strong", match[2]));
    else if (card) {
      const button = node("button", match[0], "citation");
      button.setAttribute("aria-label", "출처 " + match[1] + " 보기");
      button.addEventListener("click", () => {
        card.open = true;
        card.querySelector("summary").focus();
      });
      parent.append(button);
    } else parent.append(document.createTextNode(match[0]));
    position = match.index + match[0].length;
  }
  parent.append(document.createTextNode(text.slice(position)));
}

function renderAnswer(result) {
  const message = node("article", "", "message");
  message.append(node("h3", "보고서 에이전트"));
  const cards = (result.sources || []).map((source, index) => sourceCard(source,
    "[" + (index + 1) + "] " + [source.title || "보고서", source.page + "쪽", "v" + source.revision].join(" · "),
    () => {
      if (chatting || message !== $("chat-log").lastElementChild) {
        status("chat-status", "이전 답변은 해당 출처의 원문 PDF 링크를 사용하세요.", true);
        return;
      }
      sendQuestion("직전 답변의 출처 [" + (index + 1) + "] 원문을 보여줘.");
    },
  ));
  const answer = node("p", "", "answer");
  appendInline(answer, result.answer, cards);
  message.append(answer);
  const coverage = result.summary_coverage;
  if (coverage) message.append(node("p", "요약 범위 " + coverage.processed_pages.length + "/" + coverage.total_pages
    + "쪽 · v" + coverage.revision, "muted"));
  for (const calculation of result.calculations || []) {
    if (!calculation.formulae?.length) continue;
    const details = node("details", "", "calculation");
    details.append(node("summary", "계산 근거"));
    for (const formula of calculation.formulae) {
      const expression = formula.expression.replace(/\d+(?:\.\d+)?/g, number => {
        const [integer, fraction] = number.split(".");
        const grouped = integer.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
        return fraction === undefined ? grouped : grouped + "." + fraction;
      });
      details.append(node("p", expression));
    }
    message.append(details);
  }
  if (result.scope_choices?.length) {
    const picker = node("div", "", "scope-choices");
    for (const choice of result.scope_choices) {
      const group = node("section", "", "scope-choice");
      const button = node("button", choice.label, "secondary");
      button.type = "button";
      button.addEventListener("click", () => {
        if (message !== $("chat-log").lastElementChild) {
          status("chat-status", "이전 선택지입니다. 비교 질문을 다시 보내 주세요.", true);
          return;
        }
        sendQuestion(choice.label, {request_id: result.request_id, scope: choice.scope});
      });
      group.append(button, node("p", choice.preview, "muted"));
      const evidence = node("details");
      evidence.append(node("summary", "후보 원문"));
      for (const id of choice.source_ids) {
        const source = result.sources.find(item => item.id === id);
        if (source) evidence.append(sourceCard(source, [source.title, source.page + "쪽", source.excerpt].join(" · ")));
      }
      group.append(evidence);
      picker.append(group);
    }
    message.append(picker);
  } else {
    message.append(...cards);
  }
  $("chat-log").append(message);
}

async function sendQuestion(question, comparisonChoice = null) {
  if (chatting || !question) return;
  if (selectionLost) {
    status("chat-status", "보고서를 다시 선택하거나 전체 문서로 전환해 주세요.", true);
    return;
  }
  const scope = [...selected];
  chatting = true;
  controls();
  $("chat-log").append(node("article", question, "message user"));
  status("chat-status", "보고서를 읽고 답변을 준비하는 중입니다.");
  try {
    if (!session) session = (await post("/sessions", {})).session_id;
    const result = await post("/sessions/" + encodeURIComponent(session) + "/messages", {
      question, scope_mode:scope.length ? "selected" : "all", report_ids:scope,
      ...(comparisonChoice ? {comparison_choice: comparisonChoice} : {}),
    });
    renderAnswer(result);
    status("chat-status", {
      needs_clarification:"확인할 조건이 있습니다.", insufficient_evidence:"확인할 수 있는 근거가 부족합니다.",
      partial:"일부 항목만 확인했습니다.",
    }[result.status] || "");
  } catch (error) {
    if (error.code === "SESSION_NOT_FOUND") {
      session = null;
      status("chat-status", "대화가 만료됐습니다. 다음 질문은 새 대화에서 시작합니다.", true);
    } else status("chat-status", error.message, true);
  } finally {
    chatting = false;
    controls();
    $("question").focus({preventScroll:true});
  }
}

$("chat-form").addEventListener("submit", event => {
  event.preventDefault();
  const question = $("question").value.trim();
  if (question) {
    $("question").value = "";
    sendQuestion(question);
  }
});
$("new-chat").addEventListener("click", () => {
  session = null;
  $("chat-log").replaceChildren();
  status("chat-status", "새 대화가 시작됐습니다.");
  $("question").focus();
});
$("summarize").addEventListener("click", () => sendQuestion("선택한 보고서 한 편 전체를 요약해줘. 주요 실적과 변동 요인을 포함해줘."));
$("compare").addEventListener("click", () => {
  const [first, last] = chosen().sort((a, b) => a.report_period.localeCompare(b.report_period));
  if (!first || !last) return;
  const company = first.issuer && first.issuer === last.issuer ? first.issuer : "";
  if (!company) {
    $("question").value = first.report_period + "와 " + last.report_period + "의 ";
    $("question").focus();
    status("chat-status", "비교할 회사와 지표를 질문에 입력하세요.");
    return;
  }
  sendQuestion(company + " 연결 기준으로 " + first.report_period + "를 기준 기간, " + last.report_period
    + "를 대상 기간으로 각 보고서의 최초 발표 매출액과 영업이익을 비교해줘. 증감액과 증감률도 계산해줘.");
});
refresh();
