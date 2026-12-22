/* translate.js — automatic translation and translation checks for Step 2 */
(function () {
  "use strict";

  const SETTINGS_KEY = "lecture-dub-translate-settings";
  const JOB_KEY = "lecture-dub-active-translation-job";
  const $ = id => document.getElementById(id);
  const ui = {
    source: $("translate-source"), provider: $("translate-provider"), model: $("translate-model"),
    models: $("translate-models"), loadModels: $("btn-load-models"), key: $("translate-key"),
    keyHint: $("translate-key-hint"), glossary: $("translate-glossary"), notes: $("translate-notes"), draft: $("btn-draft-glossary"), start: $("btn-translate"),
    check: $("btn-check-translation"), progress: $("translate-progress"), fill: $("translate-progress-fill"),
    stage: $("translate-stage"), percent: $("translate-percent"), result: $("translate-result"),
  };
  if (!ui.start) return;

  let providers = [];
  let running = false;

  function settings() {
    try { return JSON.parse(localStorage.getItem(SETTINGS_KEY) || "{}"); } catch { return {}; }
  }

  // The API key is deliberately not saved.
  function save() {
    const saved = settings();
    const models = { ...saved.models, [ui.provider.value]: ui.model.value.trim() };
    localStorage.setItem(SETTINGS_KEY, JSON.stringify({
      ...saved, provider: ui.provider.value, models, glossary: ui.glossary.value,
      notes: { ...saved.notes, [ui.source.value]: ui.notes.value },
    }));
  }

  function currentProvider() {
    return providers.find(item => item.id === ui.provider.value) || {};
  }

  function updateButtons() {
    ui.start.disabled = running || !ui.source.value || !ui.model.value.trim();
    ui.draft.disabled = ui.start.disabled;
    ui.check.disabled = running || !ui.source.value;
  }

  function setPill(text, kind) {
    const pill = $("badge-translate");
    pill.textContent = text;
    pill.className = `status-pill ${kind}`;
  }

  function listOf(lines) {
    const list = document.createElement("ul");
    for (const line of lines) {
      const item = document.createElement("li");
      item.textContent = line;
      list.appendChild(item);
    }
    return list;
  }

  function showResult(title, lines = [], kind = "success", decisions = []) {
    ui.result.hidden = false;
    ui.result.className = `translate-result ${kind}`;
    const heading = document.createElement("strong");
    heading.textContent = title;
    ui.result.replaceChildren(heading);
    if (lines.length) ui.result.appendChild(listOf(lines));
    if (!decisions.length) return;
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = `AI가 번역 전에 정한 내용 ${decisions.length}개 보기`;
    details.append(summary, listOf(decisions.map(describe)));
    ui.result.appendChild(details);
  }

  async function request(url, body) {
    const response = await fetch(url, body ? {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    } : { cache: "no-store" });
    const data = await response.json();
    if (!response.ok) {
      const error = new Error(data.error || `HTTP ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function renderProvider() {
    const provider = currentProvider();
    ui.key.value = "";
    ui.key.disabled = !provider.needs_key;
    ui.key.placeholder = !provider.needs_key ? "필요 없음" : provider.key_ready ? "환경변수의 키를 사용합니다" : "API 키 입력";
    ui.keyHint.textContent = provider.needs_key
      ? `키는 저장하지 않습니다. 매번 입력하지 않으려면 ${provider.key_env} 환경변수를 설정하세요.`
      : "Ollama를 먼저 실행하고 모델을 받아 두세요.";
    ui.model.value = settings().models?.[provider.id] || provider.default_model || "";
    ui.models.replaceChildren();
    updateButtons();
  }

  function renderNotes() {
    ui.notes.value = settings().notes?.[ui.source.value] || "";
  }

  async function loadSources(preferred = "") {
    try {
      const data = await request("/api/files");
      const previous = preferred || ui.source.value;
      const files = (data.en || []).filter(file => file.type === "vtt");
      ui.source.replaceChildren(...files.map(file => new Option(file.name, file.path)));
      if (!files.length) ui.source.add(new Option("먼저 Step 1에서 자막을 추출하세요", ""));
      if (files.some(file => file.path === previous)) ui.source.value = previous;
      renderNotes();
    } catch { /* keep the current list */ }
    updateButtons();
  }

  async function selectExtracted(files) {
    let preferred = files[0]?.path || "";
    const videoId = (files[0]?.name.match(/\[([\w-]{11})\]/) || [])[1];
    if (videoId) {
      try {
        const data = await request(`/api/subtitle-quality?video_id=${encodeURIComponent(videoId)}`);
        preferred = (data.files || []).find(file => file.recommended)?.path || preferred;
      } catch { /* use the first extracted file */ }
    }
    await loadSources(preferred);
  }

  function translationRequest() {
    return {
      source: ui.source.value, provider: ui.provider.value, model: ui.model.value.trim(),
      api_key: ui.key.value.trim(), glossary: ui.glossary.value, notes: ui.notes.value,
    };
  }

  function describe(finding) {
    const kept = finding.sure ? "" : " · 확실하지 않아 영어 그대로 둠";
    return `${finding.time} [${finding.kind_name}${kept}] ${finding.line}${finding.reason ? ` (${finding.reason})` : ""}`;
  }

  function addLines(field, findings) {
    field.value = [field.value.trim(), ...findings.map(item => item.line)].filter(Boolean).join("\n");
  }

  // Adds only new decisions, so lines the learner corrected stay as they are.
  async function reviewSubtitles() {
    const body = translationRequest();
    setPill("자막 점검 중...", "loading");
    showResult("번역하기 전에 잘못 받아쓴 말과 전문용어를 찾는 중입니다. 강의 길이에 따라 몇 분 걸릴 수 있습니다.");
    const { findings } = await request("/api/translate/review", body);
    addLines(ui.glossary, findings.filter(item => item.shared));
    addLines(ui.notes, findings.filter(item => !item.shared));
    save();
    const saved = settings();
    localStorage.setItem(SETTINGS_KEY, JSON.stringify({
      ...saved, reviewed: [...new Set([...(saved.reviewed || []), body.source])],
    }));
    setPill("점검 완료", "done");
    return findings;
  }

  async function run(action) {
    save();
    running = true;
    updateButtons();
    try {
      await action();
    } catch (error) {
      setPill("실패", "error");
      showResult(error.message, [], "error");
    } finally {
      running = false;
      updateButtons();
    }
  }

  async function monitor(jobId, findings = []) {
    running = true;
    updateButtons();
    setPill("번역 중...", "loading");
    ui.progress.hidden = false;
    ui.result.hidden = true;
    let failures = 0;
    try {
      while (true) {
        try {
          const job = await request(`/api/translate/${encodeURIComponent(jobId)}`);
          failures = 0;
          ui.fill.style.width = `${job.percent}%`;
          ui.percent.textContent = `${job.percent}%`;
          ui.stage.textContent = job.message;
          if (job.status === "complete") {
            localStorage.removeItem(JOB_KEY);
            setPill("번역 완료", "done");
            showResult(
              job.warnings.length
                ? `${job.message} 확인할 구간이 ${job.warnings.length}개 있습니다.`
                : `${job.message} 번역 검사에서 문제가 없었습니다.`,
              job.warnings, job.warnings.length ? "needs-check" : "success", findings,
            );
            // The dub is made from the reading file; the caption file is for the screen.
            window.dispatchEvent(new CustomEvent("lecture-dub-korean-vtt", { detail: job.speech_file }));
            return;
          }
          if (job.status === "error") throw Object.assign(new Error(job.message), { final: true });
        } catch (error) {
          failures += 1;
          const lost = error.status === 404;
          if (error.final || lost || failures >= 10) {
            localStorage.removeItem(JOB_KEY);
            setPill(lost ? "중단됨" : "실패", "error");
            showResult(lost ? "서버가 재시작되어 번역이 중단됐습니다. 다시 누르면 번역한 구간부터 이어서 합니다." : error.message, [], "error");
            return;
          }
        }
        await new Promise(resolve => setTimeout(resolve, 1000));
      }
    } finally {
      running = false;
      ui.progress.hidden = true;
      updateButtons();
    }
  }

  ui.start.addEventListener("click", () => run(async () => {
    const reviewed = (settings().reviewed || []).includes(ui.source.value);
    const findings = reviewed ? [] : await reviewSubtitles();
    const job = await request("/api/translate", translationRequest());
    localStorage.setItem(JOB_KEY, job.id);
    await monitor(job.id, findings);
  }));

  ui.draft.addEventListener("click", () => run(async () => {
    const findings = await reviewSubtitles();
    showResult(
      findings.length ? `새로 찾은 ${findings.length}개를 용어집과 번역 노트에 추가했습니다.` : "새로 추가할 내용이 없습니다.",
      [], "success", findings,
    );
  }));

  ui.loadModels.addEventListener("click", async () => {
    ui.loadModels.disabled = true;
    try {
      const data = await request("/api/translate/models", { provider: ui.provider.value, api_key: ui.key.value.trim() });
      ui.models.replaceChildren(...data.models.map(model => new Option(model, model)));
      showResult(`모델 ${data.models.length}개를 불러왔습니다. 모델 칸을 눌러 고르세요.`);
      ui.model.value = ui.model.value || (data.models.length === 1 ? data.models[0] : "");
      ui.model.focus();
    } catch (error) {
      showResult(error.message, [], "error");
    } finally {
      ui.loadModels.disabled = false;
      updateButtons();
    }
  });

  ui.check.addEventListener("click", async () => {
    try {
      const data = await request("/api/translate/check", { source: ui.source.value, translated: $("select-ko-vtt").value });
      showResult(
        data.problems.length ? `확인할 내용이 ${data.problems.length}개 있습니다.` : "번역 검사에서 문제가 없었습니다.",
        data.problems, data.problems.length ? "needs-check" : "success",
      );
    } catch (error) {
      showResult(error.message, [], "error");
    }
  });

  ui.provider.addEventListener("change", () => { renderProvider(); save(); });
  ui.model.addEventListener("input", updateButtons);
  ui.model.addEventListener("change", save);
  ui.glossary.addEventListener("change", save);
  ui.notes.addEventListener("change", save);
  ui.source.addEventListener("change", () => { renderNotes(); updateButtons(); });
  window.addEventListener("lecture-dub-extracted", event => selectExtracted(event.detail || []));

  (async function init() {
    const saved = settings();
    ui.glossary.value = saved.glossary || "";
    await loadSources();
    try {
      providers = (await request("/api/translate/providers")).providers;
      ui.provider.replaceChildren(...providers.map(item => new Option(item.name, item.id)));
      if (providers.some(item => item.id === saved.provider)) ui.provider.value = saved.provider;
      renderProvider();
    } catch (error) {
      showResult(`번역 설정을 불러오지 못했습니다: ${error.message}`, [], "error");
    }
    const jobId = localStorage.getItem(JOB_KEY);
    if (jobId) monitor(jobId);
  })();
})();
