/**
 * src/injector.js — Multi-language DOM localizer, native Appearance language selector & phrase collector
 * Zero external dependencies, WeakMap restoration, instant CDP binding switch.
 */
(() => {
  const HARD_SKIP_CONTAINER_SEL = [
    'code',
    'pre',
    'kbd',
    'samp',
    'script',
    'style',
    'noscript',
    'textarea',
    'input',
    '[contenteditable="true"]',
    '.monaco-editor',
    '.monaco-diff-editor',
    '.explorer-folders-view',
    '.tabs-and-actions-container .tab-label',
    '.breadcrumbs-below-tabs',
    '#status\\.scm',
    '.xterm',
    '[data-testid="user-message-content"]',
    '[data-testid="conversation-row-sidebar"] a[href^="/c/"]',
    '[data-testid="conversation-row-sidebar"] span.truncate',
    '[data-testid="conversation-row-history"] a[href^="/c/"]',
    '[data-testid="conversation-row-history"] span.truncate',
    '[data-testid="conversation-navigator-turn"]',
    '[data-testid="breadcrumb-segment"]',
    '[data-agi18n-ignore="true"]'
  ].join(', ');

  const MARKDOWN_CONTAINER_SEL = '.prose, .markdown, [data-markdown-root]';

  const SKIP_FORM_PARENT_SEL = [
    '.monaco-editor',
    '.monaco-diff-editor',
    '.explorer-folders-view',
    '.tabs-and-actions-container .tab-label',
    '.breadcrumbs-below-tabs',
    '#status\\.scm',
    '.xterm',
    '[data-markdown-root]',
    '[data-testid="user-message-content"]'
  ].join(', ');

  const PROTECTED_ENTITY_NAME_SEL = [
    '[data-testid="branch-pill-trigger"]',
    '[data-testid="project-branch-picker"]',
    '[data-testid="project-selector-trigger"]',
    '[data-testid="workspace-name"]',
    '[data-testid="sidebar-project-title"]',
    '[data-testid="sidebar-group-title"]'
  ].join(', ');

  const SKIP_NATIVE_MENU_ID_RE =
    /^(?:project-(?!new$|remove$)|group-(?!new$|remove$)|workspace-(?!new$|remove$)|branch-|recent-item-|message-timestamp$)/i;

  const KEEP_UNTRANSLATED_EXACT = new Set([
    'Minimal',
    'Low',
    'Medium',
    'High',
    'Extra',
    'Extra High',
    'XHigh',
    'Max',
    'Orchestrator',
    'Orchestrator (Carbon)',
    'Orchestrator (Argon)',
    'Orchestrator (Neon)',
    'Antigravity',
    'Antigravity IDE',
    'Antigravity Insiders',
    'Google Antigravity',
    'Gemini',
    'Google',
    'Google Data Cloud',
    'Claude',
    'GitHub',
    'Google Drive',
    'Google Cloud',
    'VS Code',
    'MCP',
    'SSH',
    'WSL',
    'PDF',
    'HTML',
    'JSON',
    'Markdown',
    'Worktree',
    'Ctrl',
    'Alt',
    'Shift',
    'Cmd',
    'Enter',
    'Ctrl+Enter',
    'Cmd+Enter',
    'Shift+Enter',
    'Tari',
    'Nord',
    'Google Sans',
    'Google AI Ultra',
    'Google AI Pro',
    'Desktop Live',
    'Chrome Live',
    'Colab Workbench'
  ]);

  const MENU_SCOPE_SEL =
    '[role="menu"], [role="menuitem"], [role="menuitemcheckbox"], [role="menuitemradio"], [role="listbox"], [role="option"], [role="tooltip"], [data-testid*="menu"], [data-testid*="popover"], label';

  const CONTROL_SCOPE_SEL = `${MENU_SCOPE_SEL}, button, [role="button"], [role="tab"], [role="combobox"], [role="radio"], [role="switch"], [aria-haspopup], summary, th`;

  const MENU_ONLY_LABELS = new Set(['Repo', 'Subtitle', 'Subtitles', 'Decorations']);

  const CONTROL_ONLY_LABELS = new Set([
    'Fork',
    'Branch',
    'Send',
    'Skip',
    'Find',
    'Hide',
    'Create',
    'Preview',
    'Download',
    'Dismiss',
    'Decline',
    'Folders',
    'Themes',
    'Standalone',
    'No',
    'Reset',
    'Relaunch',
    'Mute',
    'Unmute',
    'Reorder',
    'Rewind'
  ]);

  const PROTECTED_ARIA_LABELS = new Set(['Cancel']);

  const RE_LOCALIZED_SCRIPT = /[\u00c0-\u024f\u0400-\u04ff\u0900-\u097f\u0e00-\u0e7f\u1e00-\u1eff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]/;
  const RE_ALPHA = /[A-Za-z]/;
  const RE_PURE_ASCII_WORDS = /^\s*[A-Za-z][A-Za-z\s]*\s*$/;
  const RE_CANDIDATE_SKIP =
    /^(?:https?:\/\/|file:\/\/|vscode-file:\/\/|sidecar:\/\/|[A-Za-z]:\\|\/[\w.-]+\/|~\/|[@#-][\w.-]+|\S+@\S+\.\S+|\d+(?:\.\d+)*%?$|\d+[smhdw](?:\s+\d+[smhdw])*$|[0-9a-f]{8}-[0-9a-f-]{27}|v?\d+\.\d+\.\d+|[\w.-]+\.(?:md|json|mjs|js|cjs|ts|tsx|jsx|py|sh|cmd|bat|ps1|png|jpg|jpeg|gif|webp|svg|mp4|m4a|mp3|wav|txt|yml|yaml|toml|lock|css|html|pdf|zip)$)/i;
  const SKIP_COLLECT_CONTAINER_SEL =
    '[data-testid*="message"], [data-testid*="turn"], [data-testid*="terminal"], [data-testid*="history"], [data-testid="tab-file-tree-sidebar"], [aria-label="File path breadcrumbs"], [class*="xterm"]';
  const RE_MODEL_NAME = /^(?:Gemini|Claude|GPT|Llama|Qwen|DeepSeek)\b/i;

  const UNIT_KEY_NORM = {
    s: 's',
    sec: 's',
    secs: 's',
    second: 's',
    seconds: 's',
    m: 'm',
    min: 'm',
    mins: 'm',
    minute: 'm',
    minutes: 'm',
    h: 'h',
    hr: 'h',
    hrs: 'h',
    hour: 'h',
    hours: 'h',
    d: 'd',
    day: 'd',
    days: 'd',
    w: 'w',
    mo: 'mo',
    y: 'y',
    yr: 'y',
    yrs: 'y'
  };

  const MONTH_INDEX = {
    jan: 1,
    feb: 2,
    mar: 3,
    apr: 4,
    may: 5,
    jun: 6,
    jul: 7,
    aug: 8,
    sep: 9,
    oct: 10,
    nov: 11,
    dec: 12
  };

  const LANG_UI_LABELS = {
    en: {
      title: 'Display Language',
      desc: 'Choose the display language for the Antigravity interface.',
      aiTitle: 'Sync AI Thinking & Reply Language',
      aiDesc: 'Instruct the agent to think, summarize tool steps, and reply in the selected display language (off by default).'
    },
    'zh-CN': {
      title: '界面语言',
      desc: '选择 Antigravity 客户端界面的显示语言（实时生效）。',
      aiTitle: '同步 AI 思考与回复语言',
      aiDesc: '开启后自动让智能体的内部思考链、步骤摘要与回复跟随当前界面语言（默认关闭）。'
    },
    'zh-TW': {
      title: '介面語言',
      desc: '選擇 Antigravity 應用程式的介面顯示語言（即時生效）。',
      aiTitle: '同步 AI 思考與回覆語言',
      aiDesc: '開啟後自動讓 AI 代理的內部思考過程、步驟摘要與回覆跟隨目前介面語言（預設關閉）。'
    },
    'zh-SG': {
      title: '界面语言',
      desc: '选择 Antigravity 客户端界面的显示语言（实时生效）。',
      aiTitle: '同步 AI 思考与回复语言',
      aiDesc: '开启后让 Agent 内部思考与回复使用中文并保留常见英文技术术语（默认关闭）。'
    },
    ja: {
      title: '表示言語',
      desc: 'Antigravity インターフェースの表示言語を選択します（即時反映）。',
      aiTitle: 'AI の思考と回答言語を同期',
      aiDesc: '有効にすると、エージェントの思考プロセス・ステップ要約・回答を表示言語に合わせます（既定オフ）。'
    },
    ko: {
      title: '표시 언어',
      desc: 'Antigravity 인터페이스의 표시 언어를 선택합니다 (즉시 적용).',
      aiTitle: 'AI 사고 및 답변 언어 동기화',
      aiDesc: '활성화하면 에이전트의 내부 사고 과정, 단계 요약 및 응답 언어를 현재 표시 언어와 맞춥니다 (기본 꺼짐).'
    },
    vi: {
      title: 'Ngôn ngữ hiển thị',
      desc: 'Chọn ngôn ngữ hiển thị cho giao diện Antigravity (áp dụng ngay).',
      aiTitle: 'Đồng bộ ngôn ngữ suy luận & phản hồi AI',
      aiDesc: 'Tự động hướng dẫn Agent suy nghĩ, tóm tắt bước và trả lời bằng ngôn ngữ hiển thị hiện tại (mặc định tắt).'
    },
    hi: {
      title: 'प्रदर्शन भाषा',
      desc: 'Antigravity इंटरफ़ेस के लिए प्रदर्शन भाषा चुनें (तुरंत लागू)।',
      aiTitle: 'AI सोच और उत्तर भाषा सिंक करें',
      aiDesc: 'चालू करने पर एजेंट की आंतरिक सोच और उत्तर वर्तमान प्रदर्शन भाषा में होंगे (डिफ़ॉल्ट बंद)।'
    },
    id: {
      title: 'Bahasa Tampilan',
      desc: 'Pilih bahasa tampilan untuk antarmuka Antigravity (langsung aktif).',
      aiTitle: 'Sinkronkan Bahasa Berpikir & Balasan AI',
      aiDesc: 'Arahkan agen untuk berpikir dan membalas sesuai bahasa tampilan saat ini (nonaktif secara default).'
    },
    th: {
      title: 'ภาษาที่แสดง',
      desc: 'เลือกภาษาสำหรับหน้าจอ Antigravity (มีผลทันที)',
      aiTitle: 'ซิงค์ภาษาการคิดและคำตอบของ AI',
      aiDesc: 'ให้เอเจนต์คิด สรุปขั้นตอน และตอบกลับตามภาษาที่แสดงในปัจจุบัน (ปิดเป็นค่าเริ่มต้น)'
    },
    es: {
      title: 'Idioma de la interfaz',
      desc: 'Elige el idioma de visualización para Antigravity (cambio instantáneo).',
      aiTitle: 'Sincronizar idioma de pensamiento y respuesta de IA',
      aiDesc: 'Indica al agente que razone y responda en el idioma de visualización seleccionado (desactivado por defecto).'
    },
    fr: {
      title: 'Langue d’affichage',
      desc: 'Choisissez la langue de l’interface Antigravity (application immédiate).',
      aiTitle: 'Synchroniser la langue de réflexion et de réponse IA',
      aiDesc: 'Invite l’agent à réfléchir et répondre dans la langue d’affichage choisie (désactivé par défaut).'
    },
    de: {
      title: 'Anzeigesprache',
      desc: 'Wählen Sie die Anzeigesprache für die Antigravity-Oberfläche (sofort aktiv).',
      aiTitle: 'KI-Denk- und Antwortsprache synchronisieren',
      aiDesc: 'Weist den Agenten an, in der gewählten Anzeigesprache zu denken und zu antworten (standardmäßig aus).'
    },
    pt: {
      title: 'Idioma de exibição',
      desc: 'Escolha o idioma da interface do Antigravity (aplicado instantaneamente).',
      aiTitle: 'Sincronizar idioma de raciocínio e resposta da IA',
      aiDesc: 'Orienta o agente a raciocinar e responder no idioma de exibição selecionado (desativado por padrão).'
    },
    it: {
      title: 'Lingua di visualizzazione',
      desc: 'Scegli la lingua dell’interfaccia di Antigravity (attiva subito).',
      aiTitle: 'Sincronizza lingua di pensiero e risposta IA',
      aiDesc: 'Indica all’agente di ragionare e rispondere nella lingua di visualizzazione scelta (disattivato di default).'
    },
    ru: {
      title: 'Язык интерфейса',
      desc: 'Выберите язык отображения интерфейса Antigravity (применяется мгновенно).',
      aiTitle: 'Синхронизировать язык мыслей и ответов ИИ',
      aiDesc: 'Агент будет размышлять, описывать шаги и отвечать на выбранном языке интерфейса (по умолчанию выкл.).'
    }
  };

  function selectPluralForm(numRaw, forms) {
    const cleanNum = Number(String(numRaw ?? '').replace(/,/g, ''));
    const abs = Number.isFinite(cleanNum) ? Math.abs(cleanNum) : 0;
    if (forms.length === 2) {
      return abs === 1 ? forms[0] : forms[1];
    }
    if (forms.length >= 3) {
      if (!Number.isInteger(abs)) return forms[1];
      const mod10 = abs % 10;
      const mod100 = abs % 100;
      if (mod10 === 1 && mod100 !== 11) return forms[0];
      if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return forms[1];
      return forms[2];
    }
    return forms[0] || '';
  }

  function fillTpl(tpl, vars) {
    if (!tpl) return null;
    return tpl.replace(/\{(\w+)(?::([^{}]+))?\}/g, (_, k, pluralSpec) => {
      const val = vars[k];
      if (val === undefined) return '';
      if (pluralSpec) {
        return selectPluralForm(val, pluralSpec.split('|'));
      }
      return String(val);
    });
  }

  function formatDurationLocalized(rawDur, pat) {
    const s = String(rawDur || '').trim();
    const units = pat?.units || { d: 'd', h: 'h', m: 'm', s: 's' };
    if (s === '<1m' || s === '< 1m') return pat?.lessThanOneMin || '<1m';
    const noSpace = !/\s/.test(pat?.ago?.replace('{0}', '').replace('{unit}', '') || ' ');
    const sep = noSpace ? '' : ' ';
    return s
      .replace(/(\d+)\s*(?:days?|d)\b/gi, `$1${sep}${units.d}`)
      .replace(/(\d+)\s*(?:hours?|hrs?|h)\b/gi, `$1${sep}${units.h}`)
      .replace(/(\d+)\s*(?:minutes?|mins?|m)\b/gi, `$1${sep}${units.m}`)
      .replace(/(\d+)\s*(?:seconds?|secs?|s)\b/gi, `$1${sep}${units.s}`)
      .replace(/,\s*/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function translateStepClauseLocalized(part, pat) {
    if (!pat) return null;
    const low = part.trim().toLowerCase();
    if (pat.stepPhrases && pat.stepPhrases[low]) return pat.stepPhrases[low];
    const m = low.match(/^(explored|edited|ran)\s+(\d+)\s+(files?|artifacts?|commands?)$/);
    if (m && pat.stepVerbs && pat.stepNouns) {
      const verb = pat.stepVerbs[m[1]] || m[1];
      const nounKey = m[3].startsWith('file') ? 'file' : m[3].startsWith('artifact') ? 'artifact' : 'command';
      const noun = pat.stepNouns[nounKey] || m[3];
      return `${verb} ${m[2]} ${noun}`;
    }
    return null;
  }

  function translateDynamicPattern(trimmed, pat, dict, lowerMultiWordDict, locale = '') {
    if (!pat) return null;
    let m;
    const units = pat.units || {};
    const periods = pat.periods || {};
    const dotChar = locale.startsWith('zh') || locale === 'ja' ? '。' : '.';
    const lookupTerm = (rawTerm) => {
      const k = String(rawTerm || '').trim();
      if (!k) return k;
      if (dict && typeof dict[k] === 'string') return dict[k];
      if (lowerMultiWordDict && k.includes(' ')) {
        const hit = lowerMultiWordDict[k.toLowerCase()];
        if (typeof hit === 'string') return hit;
      }
      return k;
    };

    if ((m = trimmed.match(/^(\d+(?:\.\d+)?)%\s*left$/i))) return fillTpl(pat.pctLeft, { 0: m[1] });
    if ((m = trimmed.match(/^(\d+)\s*(s|sec|secs|m|min|mins|h|hr|hrs|d|w|mo|y|yr|yrs)\s+ago$/i))) {
      const uk = UNIT_KEY_NORM[m[2].toLowerCase()] || 's';
      return fillTpl(pat.ago, { 0: m[1], unit: units[uk] || m[2] });
    }
    if ((m = trimmed.match(/^Resets in\s+(.+)$/i))) {
      return fillTpl(pat.resetsIn, { 0: formatDurationLocalized(m[1], pat) });
    }
    if ((m = trimmed.match(/^(\d+)\s*([smhd])\s+limit,\s*resets in\s+(.+)$/i))) {
      return fillTpl(pat.windowLimitResets, {
        0: m[1],
        unit: units[m[2].toLowerCase()] || m[2],
        1: formatDurationLocalized(m[3], pat)
      });
    }
    if ((m = trimmed.match(/^(Weekly|Daily|Monthly)\s+limit,\s*resets in\s+(.+)$/i))) {
      return fillTpl(pat.namedLimitResets, {
        period: periods[m[1].toLowerCase()] || m[1],
        0: formatDurationLocalized(m[2], pat)
      });
    }
    if (pat.usedHourLimitRefresh && (m = trimmed.match(/^You have used some of your (\d+)-hour limit,\s*it will fully refresh in\s+(.+?)(\.)?$/i))) {
      const sentence = fillTpl(pat.usedHourLimitRefresh, { 0: m[1], 1: formatDurationLocalized(m[2], pat) });
      return sentence ? (m[3] && !sentence.endsWith(dotChar) ? sentence + dotChar : sentence) : null;
    }
    if (pat.usedNamedLimitRefresh && (m = trimmed.match(/^You have used some of your (weekly|daily|monthly) limit,\s*it will fully refresh in\s+(.+?)(\.)?$/i))) {
      const sentence = fillTpl(pat.usedNamedLimitRefresh, {
        period: periods[m[1].toLowerCase()] || m[1],
        0: formatDurationLocalized(m[2], pat)
      });
      return sentence ? (m[3] && !sentence.endsWith(dotChar) ? sentence + dotChar : sentence) : null;
    }
    if ((m = trimmed.match(/^(.+?)\s+(Weekly|Daily|Monthly)\s+limit$/i))) {
      return fillTpl(pat.modelNamedLimit, {
        0: m[1].trim(),
        period: periods[m[2].toLowerCase()] || m[2]
      });
    }
    if ((m = trimmed.match(/^(\d+)\s+files?\s+changed$/i))) return fillTpl(pat.filesChanged, { 0: m[1] });
    if ((m = trimmed.match(/^(\d+)\s+tools?$/i))) return fillTpl(pat.toolsCount, { 0: m[1] });
    if ((m = trimmed.match(/^(\d+)\s+tools?\s+excluded$/i))) return fillTpl(pat.toolsExcluded, { 0: m[1] });
    if ((m = trimmed.match(/^(\d+)\s+active\s+conversations$/i))) return fillTpl(pat.activeConvs, { 0: m[1] });
    if ((m = trimmed.match(/^(\d+)\s+updates?$/i))) return fillTpl(pat.updatesCount, { 0: m[1] });
    if ((m = trimmed.match(/^(\d+)\s+projects?$/i))) return fillTpl(pat.projectsCount, { 0: m[1] });
    if ((m = trimmed.match(/^See all\s*\((\d+)\)$/i))) return fillTpl(pat.seeAll, { 0: m[1] });
    if (pat.showMoreCount && (m = trimmed.match(/^Show\s+(\d+)\s+more$/i))) return fillTpl(pat.showMoreCount, { 0: m[1] });
    if ((m = trimmed.match(/^Show\s+(\d+)\s+more\s+subagents?$/i))) return fillTpl(pat.showMoreSubagents, { 0: m[1] });
    if (pat.tasksRunning && (m = trimmed.match(/^(\d+)\s+tasks?\s+running$/i))) return fillTpl(pat.tasksRunning, { 0: m[1] });
    if (pat.subagentsRunning && (m = trimmed.match(/^(\d+)\s+subagents?\s+running$/i))) return fillTpl(pat.subagentsRunning, { 0: m[1] });
    if (pat.bgTasksRunning && (m = trimmed.match(/^(\d+)\s+background\s+tasks?\s+running$/i))) return fillTpl(pat.bgTasksRunning, { 0: m[1] });
    if (pat.pinnedConvs && (m = trimmed.match(/^(\d+)\s+pinned\s+conversations?$/i))) return fillTpl(pat.pinnedConvs, { 0: m[1] });
    if (pat.selectSidebarItem && (m = trimmed.match(/^Select\s+Sidebar\s+Item\s+(\d+)$/i))) return fillTpl(pat.selectSidebarItem, { 0: m[1] });
    if (pat.showBreakdowns && (m = trimmed.match(/^Show\s+(\d+)\s+breakdowns?$/i))) return fillTpl(pat.showBreakdowns, { 0: m[1] });
    if (pat.hideBreakdowns && (m = trimmed.match(/^Hide\s+(\d+)\s+breakdowns?$/i))) return fillTpl(pat.hideBreakdowns, { 0: m[1] });
    if (pat.stepsShowPlan && (m = trimmed.match(/^(\d+)\/(\d+)\s+steps?\.\s*Show plan\.?$/i))) {
      return fillTpl(pat.stepsShowPlan, { 0: m[1], 1: m[2] });
    }
    if (pat.stepsProgress && (m = trimmed.match(/^(\d+)\/(\d+)\s+steps?$/i))) return fillTpl(pat.stepsProgress, { 0: m[1], 1: m[2] });
    if (pat.planStepsDone && (m = trimmed.match(/^Plan,\s*(\d+)\s+of\s+(\d+)\s+steps?\s+done$/i))) {
      return fillTpl(pat.planStepsDone, { 0: m[1], 1: m[2] });
    }
    if (pat.pctUsed && (m = trimmed.match(/^(\d+(?:\.\d+)?)%\s+used$/i))) {
      return fillTpl(pat.pctUsed, { 0: m[1] });
    }
    if (pat.tokensOfTotal && (m = trimmed.match(/^([\d.,]+\s*[KMB]?)\s+of\s+([\d.,]+\s*[KMB]?)\s+tokens?$/i))) {
      return fillTpl(pat.tokensOfTotal, { 0: m[1].trim(), 1: m[2].trim() });
    }
    if (pat.contextWindowPctFull && (m = trimmed.match(/^Context window\s+(\d+(?:\.\d+)?)%\s+full$/i))) {
      return fillTpl(pat.contextWindowPctFull, { 0: m[1] });
    }
    if (pat.pctContextWindowUsed && (m = trimmed.match(/^(\d+(?:\.\d+)?)%\s+of the context window used$/i))) {
      return fillTpl(pat.pctContextWindowUsed, { 0: m[1] });
    }
    if (pat.tokenCategoryCount && (m = trimmed.match(/^(Rules|Skills|Mcp Tools|MCP Tools|System|Conversation|Context|Tools|Memory|Files):\s*([\d,]+)\s*tokens?$/i))) {
      const catKey = m[1].trim();
      const catMap = pat.tokenCategories || {};
      const catLabel = catMap[catKey.toLowerCase()] || lookupTerm(catKey);
      return fillTpl(pat.tokenCategoryCount, { 0: catLabel, 1: m[2] });
    }
    if (pat.loadOlderShowing && (m = trimmed.match(/^Load older messages,\s*showing\s+(\d+)\s+of\s+(\d+)$/i))) {
      return fillTpl(pat.loadOlderShowing, { 0: m[1], 1: m[2] });
    }
    if (pat.noMoreOlderShowing && (m = trimmed.match(/^No more older messages,\s*showing\s+(\d+)\s+of\s+(\d+)$/i))) {
      return fillTpl(pat.noMoreOlderShowing, { 0: m[1], 1: m[2] });
    }
    if (pat.turnOf && (m = trimmed.match(/^Turn\s+(\d+)\s+of\s+(\d+)$/i))) {
      return fillTpl(pat.turnOf, { 0: m[1], 1: m[2] });
    }
    if (pat.stillThinkingSec && (m = trimmed.match(/^Still thinking,\s*(\d+)\s*seconds?$/i))) {
      return fillTpl(pat.stillThinkingSec, { 0: m[1] });
    }
    if ((m = trimmed.match(/^Worked for\s+([<0-9smhd\s]+?)\s*·\s*(\d+)\s+updates?$/i))) {
      return fillTpl(pat.workedUpdates, { 0: formatDurationLocalized(m[1], pat), 1: m[2] });
    }
    if ((m = trimmed.match(/^Worked for\s+([<0-9smhd]+(?:\s+\d+[smhd])*)$/i))) {
      return fillTpl(pat.workedFor, { 0: formatDurationLocalized(m[1], pat) });
    }
    if ((m = trimmed.match(/^(?:Thought|Thinking)\s+for\s+([<0-9smhd]+(?:\s+\d+[smhd])*)$/i))) {
      return fillTpl(pat.thoughtFor, { 0: formatDurationLocalized(m[1], pat) });
    }
    if ((m = trimmed.match(/^Running for\s+([<0-9smhd]+(?:\s+\d+[smhd])*)$/i))) {
      return fillTpl(pat.runningFor, { 0: formatDurationLocalized(m[1], pat) });
    }
    if (pat.runningTask && (m = trimmed.match(/^Running\s+(.+)$/)) && !/^for\s+\d/i.test(m[1])) {
      return fillTpl(pat.runningTask, { 0: m[1].trim() });
    }
    if (pat.searchingTask && (m = trimmed.match(/^Searching\s+(.+)$/))) {
      return fillTpl(pat.searchingTask, { 0: m[1].trim() });
    }
    if (pat.editingTask && (m = trimmed.match(/^Editing\s+(.+)$/))) {
      return fillTpl(pat.editingTask, { 0: m[1].trim() });
    }
    if (pat.readingTask && (m = trimmed.match(/^Reading\s+(.+)$/))) {
      return fillTpl(pat.readingTask, { 0: m[1].trim() });
    }
    if ((m = trimmed.match(/^Exited with code\s+(-?\d+)(\.)?$/i))) {
      return fillTpl(pat.exitedCode, { 0: m[1] }) + (m[2] ? '.' : '');
    }
    if ((m = trimmed.match(/^([^\r\n]{1,200}?)\s*·\s*Exited with code\s+(-?\d+)$/))) {
      return `${m[1].trim()} · ${fillTpl(pat.exitedCode, { 0: m[2] })}`;
    }
    if ((m = trimmed.match(/^Your Plan:\s*([^\r\n]{1,80})$/i))) {
      return fillTpl(pat.yourPlan, { 0: m[1].trim() });
    }
    if ((m = trimmed.match(/^Available AI Credits:\s*([^\r\n]{1,40})$/i))) {
      return fillTpl(pat.availableCredits, { 0: m[1].trim() });
    }
    if ((m = trimmed.match(/^Started\s+(from|during)\s+[“"](.+)[”"]$/))) {
      return fillTpl(m[1] === 'during' ? pat.startedDuring : pat.startedFrom, { 0: m[2].trim() });
    }
    if ((m = trimmed.match(/^[“"]?(\d+)\s+comments?\s+in\s+([^”"]+)[”"]?$/i))) {
      return fillTpl(pat.commentsInFile, { 0: m[1], 1: m[2].trim() });
    }
    if ((m = trimmed.match(/^Updated\s+(?:([A-Za-z]{3})\s+(\d{1,2}),\s*)?(\d{1,2}:\d{2}(?:\s*[AP]M)?)$/i))) {
      if (m[1] && m[2]) {
        const mon = MONTH_INDEX[m[1].toLowerCase()];
        if (mon) return fillTpl(pat.updatedDate, { mon, day: m[2], time: m[3] });
      }
      return fillTpl(pat.updatedTime, { time: m[3] });
    }
    if (pat.selectModelAfterTurn && (m = trimmed.match(/^Select model,\s*current:\s*(.+?)\.\s*Applies to \/btw and messages sent after this turn\.?$/i))) {
      return fillTpl(pat.selectModelAfterTurn, { 0: m[1].trim() });
    }
    if (pat.selectModelCurrent && (m = trimmed.match(/^Select model,\s*current:\s*(.+)$/i))) {
      return fillTpl(pat.selectModelCurrent, { 0: m[1].trim() });
    }
    if (pat.modelLockedRunning && (m = trimmed.match(/^Model:\s*(.+?),\s*Model cannot be changed while the agent is running$/i))) {
      return fillTpl(pat.modelLockedRunning, { 0: m[1].trim() });
    }
    if (pat.permSelectorCurrent && (m = trimmed.match(/^Agent permissions preset selector,\s*current:\s*(.+)$/i))) {
      return fillTpl(pat.permSelectorCurrent, { 0: lookupTerm(m[1]) });
    }
    if (pat.permLockedRunning && (m = trimmed.match(/^Agent permissions preset:\s*(.+?),\s*Permissions cannot be changed while the agent is running$/i))) {
      return fillTpl(pat.permLockedRunning, { 0: lookupTerm(m[1]) });
    }
    if (pat.addShortcutFor && (m = trimmed.match(/^Add shortcut for\s+(.+)$/i))) {
      return fillTpl(pat.addShortcutFor, { action: lookupTerm(m[1]) });
    }
    if (pat.removeShortcutFor && (m = trimmed.match(/^Remove shortcut\s+(.+?)\s+for\s+(.+)$/i))) {
      return fillTpl(pat.removeShortcutFor, { keys: m[1].trim(), action: lookupTerm(m[2]) });
    }
    if (pat.shortcutFor && (m = trimmed.match(/^Shortcut\s+(.+?)\s+for\s+(.+)$/i))) {
      return fillTpl(pat.shortcutFor, { keys: m[1].trim(), action: lookupTerm(m[2]) });
    }
    if (pat.closeTarget && (m = trimmed.match(/^Close\s+([^\r\n]{1,100})$/))) {
      return fillTpl(pat.closeTarget, { 0: lookupTerm(m[1]) });
    }
    if (pat.toggleTarget && (m = trimmed.match(/^Toggle\s+([^\r\n]{1,100})$/))) {
      return fillTpl(pat.toggleTarget, { 0: lookupTerm(m[1]) });
    }
    if (pat.breadcrumbProject && (m = trimmed.match(/^Project:\s+([^\r\n]{1,120})$/))) {
      return fillTpl(pat.breadcrumbProject, { 0: m[1].trim() });
    }
    if (pat.breadcrumbConversation && (m = trimmed.match(/^Conversation:\s+([^\r\n]{1,120})$/))) {
      return fillTpl(pat.breadcrumbConversation, { 0: m[1].trim() });
    }
    if (pat.sendFeedbackAs && (m = trimmed.match(/^Send feedback as\s+(\S+@\S+)$/i))) {
      return fillTpl(pat.sendFeedbackAs, { 0: m[1].trim() });
    }
    if (pat.justNow && /^(?:just now|now)$/i.test(trimmed)) {
      return pat.justNow;
    }
    if (Array.isArray(pat.greetings) && pat.greetings.length === 7) {
      const gRes = [
        [/^Hi ([\s\S]+?), what can we get done today\?$/, 0],
        [/^Hey (?!there,)([\s\S]+?), what should we build today\?$/, 1],
        [/^Hey there, what should we build today\?$/, 2],
        [/^Welcome back\. Where should we pick up\?$/, 3],
        [/^Welcome back, ([\s\S]+?)\. Where should we pick up\?$/, 4],
        [/^Good to see you\. What's next\?$/, 5],
        [/^Good to see you, ([\s\S]+?)\. What's next\?$/, 6]
      ];
      for (const [re, idx] of gRes) {
        const gm = trimmed.match(re);
        if (gm && pat.greetings[idx]) {
          return pat.greetings[idx].replace(/\{name\}/g, () => (gm[1] || '').trim());
        }
      }
    }
    if (pat.installTarget && (m = trimmed.match(/^Install\s+([^\r\n]{1,80})$/))) {
      return fillTpl(pat.installTarget, { 0: m[1].trim() });
    }
    if (pat.detailsFor && (m = trimmed.match(/^Details for\s+([^\r\n]{1,80})$/))) {
      return fillTpl(pat.detailsFor, { 0: m[1].trim() });
    }
    if (pat.moreActionsFor && (m = trimmed.match(/^More actions for\s+([^\r\n]{1,80})$/))) {
      return fillTpl(pat.moreActionsFor, { 0: m[1].trim() });
    }
    if (pat.seeMoreIn && (m = trimmed.match(/^See more in\s+([^\r\n]{1,80})$/))) {
      return fillTpl(pat.seeMoreIn, { 0: lookupTerm(m[1]) });
    }
    if (pat.pluginsIn && (m = trimmed.match(/^Plugins in\s+([^\r\n]{1,80})$/))) {
      return fillTpl(pat.pluginsIn, { 0: lookupTerm(m[1]) });
    }
    if (pat.filterSkillsRules && (m = trimmed.match(/^Filter skills and rules:\s*(.+)$/i))) {
      return fillTpl(pat.filterSkillsRules, { 0: lookupTerm(m[1]) });
    }
    if (pat.fixWithAgent && (m = trimmed.match(/^Fix with Agent:\s*(.+)$/i))) {
      return fillTpl(pat.fixWithAgent, { 0: m[1].trim() });
    }
    if (pat.plusMore && (m = trimmed.match(/^\+(\d+)\s+more$/i))) {
      return fillTpl(pat.plusMore, { 0: m[1] });
    }
    if (pat.xOfYDone && (m = trimmed.match(/^(\d+)\s+of\s+(\d+)(?:\s+(?:tasks?|steps?))?\s+done$/i))) {
      return fillTpl(pat.xOfYDone, { 0: m[1], 1: m[2] });
    }
    if (pat.waitingOnMember && (m = trimmed.match(/^Waiting on\s+@([A-Za-z0-9_-]+)$/i))) {
      return fillTpl(pat.waitingOnMember, { 0: m[1] });
    }
    if (pat.workingForMember && (m = trimmed.match(/^Working for\s+@([A-Za-z0-9_-]+)$/i))) {
      return fillTpl(pat.workingForMember, { 0: m[1] });
    }
    if (pat.stepsCount && (m = trimmed.match(/^(\d+)\s+steps?$/i))) {
      return fillTpl(pat.stepsCount, { 0: m[1] });
    }
    if (pat.moveToGroupNamed && (m = trimmed.match(/^Move to Group:\s*(.+)$/i))) {
      return fillTpl(pat.moveToGroupNamed, { 0: m[1].trim() });
    }
    if (pat.removeFromRecent && (m = trimmed.match(/^Remove\s+(.+?)\s+from\s+Recent$/i))) {
      return fillTpl(pat.removeFromRecent, { 0: m[1].trim() });
    }
    if (pat.systemDefaultApp && (m = trimmed.match(/^System default\s*\((.+)\)$/i))) {
      return fillTpl(pat.systemDefaultApp, { 0: m[1].trim() });
    }
    if (pat.suffixDefault && trimmed.endsWith(' (Default)') && trimmed.length > 10) {
      const base = trimmed.slice(0, -10).trim();
      const locBase = lookupTerm(base);
      return fillTpl(pat.suffixDefault, { 0: locBase });
    }
    if (pat.suffixExperimental && /^.+\s+\(experimental\)$/i.test(trimmed) && trimmed.length > 15) {
      const base = trimmed.replace(/\s+\(experimental\)$/i, '').trim();
      const locBase = lookupTerm(base);
      return fillTpl(pat.suffixExperimental, { 0: locBase });
    }
    if (
      pat.fileSizeLimit &&
      (m = trimmed.match(
        /^File exceeds the (\d+(?:\.\d+)?)MB display limit \((\d+(?:\.\d+)?)MB\),\s*so it can't be opened or downloaded here\.?$/i
      ))
    ) {
      return fillTpl(pat.fileSizeLimit, { 0: m[1], 1: m[2] });
    }
    if (
      pat.modelRemovedOnDate &&
      (m = trimmed.match(/^(.+?)\s+will be removed from Antigravity on\s+([A-Za-z]{3,9})\s+(\d{1,2}),\s*(\d{4})\.?$/i))
    ) {
      const monNum = MONTH_INDEX[m[2].slice(0, 3).toLowerCase()];
      if (monNum) {
        return fillTpl(pat.modelRemovedOnDate, { model: m[1].trim(), year: m[4], mon: monNum, day: m[3] });
      }
    }
    if (pat.turnsSuffix && (m = trimmed.match(/^(.+?),\s*(\d+)\s+turns?$/i)) && /\d{1,2}:\d{2}/.test(m[1])) {
      return fillTpl(pat.turnsSuffix, { 0: m[1].trim(), 1: m[2] });
    }
    if (pat.threadsOpen && (m = trimmed.match(/^(\d+)\s+threads?\s+open$/i))) {
      return fillTpl(pat.threadsOpen, { 0: m[1] });
    }
    if (pat.postsCount && (m = trimmed.match(/^(\d+)\s+posts?$/i))) {
      return fillTpl(pat.postsCount, { 0: m[1] });
    }
    if (pat.overDuration && (m = trimmed.match(/^over\s+([0-9smhd]+(?:\s+\d+[smhd])*)$/i))) {
      return fillTpl(pat.overDuration, { 0: formatDurationLocalized(m[1], pat) });
    }
    if (pat.leavingOnDate && (m = trimmed.match(/^(?:(.+?)\.\s+)?Leaving on\s+([A-Za-z]{3,9})\s+(\d{1,2})(\.)?$/i))) {
      const monKey = m[2].slice(0, 3).toLowerCase();
      const monNum = MONTH_INDEX[monKey];
      if (monNum) {
        const tail = fillTpl(pat.leavingOnDate, { mon: monNum, day: m[3] });
        if (!m[1]) return tail;
        const prefixDot = `${m[1].trim()}.`;
        const locPrefix = dict[prefixDot] || lookupTerm(m[1].trim());
        const cleanPrefix = locPrefix.replace(/[。.]+$/, '');
        const sep = pat.sentenceJoiner || ' ';
        return `${cleanPrefix}${sep}${tail}`;
      }
    }

    if (pat.changesTakeEffectRelaunch && (m = trimmed.match(/^Changes take effect after relaunching\s+(.+?)\.?$/i))) {
      return fillTpl(pat.changesTakeEffectRelaunch, { 0: m[1].trim() });
    }
    if (pat.failedToRelaunch && (m = trimmed.match(/^Failed to relaunch\s+(.+?)\.\s*Please relaunch manually\.?$/i))) {
      return fillTpl(pat.failedToRelaunch, { 0: m[1].trim() });
    }
    if (pat.savedApiKeyEndingIn && (m = trimmed.match(/^Saved Gemini API key ending in\s+(.+)$/i))) {
      return fillTpl(pat.savedApiKeyEndingIn, { 0: m[1].trim() });
    }
    if (pat.saveRuleAlwaysAllow && (m = trimmed.match(/^Save rule to always allow\s+(.+?)\?$/i))) {
      return fillTpl(pat.saveRuleAlwaysAllow, { 0: m[1].trim() });
    }
    if (
      pat.requestingPermTo &&
      (m = trimmed.match(
        /^Requesting permission to (read|write|run \(unsandboxed\)|run|use|download from|access|grant administrator access for)\s+(.+)$/i
      ))
    ) {
      const actKey = m[1].toLowerCase();
      const actLabel = (pat.permActions && pat.permActions[actKey]) || m[1];
      return fillTpl(pat.requestingPermTo, { action: actLabel, 0: m[2].trim() });
    }
    if (pat.fromWorkflow && (m = trimmed.match(/^From workflow:\s*(.+)$/i))) {
      return fillTpl(pat.fromWorkflow, { 0: m[1].trim() });
    }
    if (pat.fromWorkflow && (m = trimmed.match(/^From workflow\s*\((.+)\)$/i))) {
      return fillTpl(pat.fromWorkflow, { 0: m[1].trim() });
    }
    if (pat.yourSurfaceSetting && (m = trimmed.match(/^Your\s+(.+?)\s+setting$/i))) {
      return fillTpl(pat.yourSurfaceSetting, { 0: lookupTerm(m[1]) });
    }
    if (
      pat.bankedResetRedeemed &&
      (m = trimmed.match(/^Redeemed\s+(.+?)!\s+(.+?)\s+(?:is|are)\s+back to 100%\.?$/i))
    ) {
      return fillTpl(pat.bankedResetRedeemed, { 0: m[1].trim(), 1: lookupTerm(m[2]) });
    }
    if (pat.bankedResetExpires && (m = trimmed.match(/^(.+?)\s*·\s*Expires\s+(.+?)\s*\((.+?)\s+left\)$/i))) {
      return fillTpl(pat.bankedResetExpires, {
        0: lookupTerm(m[1]),
        1: m[2].trim(),
        2: formatDurationLocalized(m[3].trim(), pat)
      });
    }
    if (pat.updateAppOnHost && (m = trimmed.match(/^Update Antigravity on\s+(.+)$/i))) {
      return fillTpl(pat.updateAppOnHost, { 0: m[1].trim() });
    }
    if (pat.skipCount && (m = trimmed.match(/^Skip\s*\((\d+)\)$/i))) {
      return fillTpl(pat.skipCount, { 0: m[1] });
    }
    if (pat.showAllCount && (m = trimmed.match(/^Show all\s*\((\d+)\)$/i))) {
      return fillTpl(pat.showAllCount, { 0: m[1] });
    }
    if (pat.outOfQuotaResetsIn && (m = trimmed.match(/^Out of quota\s*·\s*resets in\s+(.+)$/i))) {
      return fillTpl(pat.outOfQuotaResetsIn, { 0: formatDurationLocalized(m[1], pat) });
    }
    if (pat.modelsForMode && (m = trimmed.match(/^Models for\s+(.+)$/i))) {
      return fillTpl(pat.modelsForMode, { 0: lookupTerm(m[1]) });
    }
    if (pat.chooseModelForMode && (m = trimmed.match(/^Choose model for\s+(.+)$/i))) {
      return fillTpl(pat.chooseModelForMode, { 0: lookupTerm(m[1]) });
    }
    if (pat.backToModesChooseModel && (m = trimmed.match(/^Back to modes,\s*choose model for\s+(.+)$/i))) {
      return fillTpl(pat.backToModesChooseModel, { 0: lookupTerm(m[1]) });
    }
    if (pat.thinkingEffortFor && (m = trimmed.match(/^Thinking effort for\s+(.+)$/i))) {
      return fillTpl(pat.thinkingEffortFor, { 0: lookupTerm(m[1]) });
    }
    if (pat.invitesCount && (m = trimmed.match(/^(\d+)\s+invites?$/i))) {
      return fillTpl(pat.invitesCount, { 0: m[1] });
    }
    if (pat.projectInvitationsCount && (m = trimmed.match(/^(\d+)\s+project\s+invitations?$/i))) {
      return fillTpl(pat.projectInvitationsCount, { 0: m[1] });
    }
    if (pat.invitedByUser && (m = trimmed.match(/^Invited by\s+@([A-Za-z0-9._-]+)$/i))) {
      return fillTpl(pat.invitedByUser, { 0: m[1] });
    }
    if (pat.acceptInvitationTo && (m = trimmed.match(/^Accept invitation to\s+(.+)$/i))) {
      return fillTpl(pat.acceptInvitationTo, { 0: m[1].trim() });
    }
    if (pat.declineInvitationTo && (m = trimmed.match(/^Decline invitation to\s+(.+)$/i))) {
      return fillTpl(pat.declineInvitationTo, { 0: m[1].trim() });
    }
    if (pat.declinedInviteTo && (m = trimmed.match(/^Declined invite to\s+(.+)$/i))) {
      return fillTpl(pat.declinedInviteTo, { 0: m[1].trim() });
    }
    if (pat.addedToSidebar && (m = trimmed.match(/^Added\s+(.+?)\s+to sidebar$/i))) {
      return fillTpl(pat.addedToSidebar, { 0: m[1].trim() });
    }
    if (pat.hiddenFromSidebar && (m = trimmed.match(/^Hidden\s+(.+?)\s+from sidebar$/i))) {
      return fillTpl(pat.hiddenFromSidebar, { 0: m[1].trim() });
    }
    if (pat.hideFromSidebar && (m = trimmed.match(/^Hide\s+(.+?)\s+from sidebar$/i))) {
      return fillTpl(pat.hideFromSidebar, { 0: m[1].trim() });
    }
    if (pat.showInSidebar && (m = trimmed.match(/^Show\s+(.+?)\s+in sidebar$/i))) {
      return fillTpl(pat.showInSidebar, { 0: m[1].trim() });
    }
    if (pat.moveConvToNamed && (m = trimmed.match(/^Move this conversation to\s+[“"](.+?)[”"]\?$/i))) {
      return fillTpl(pat.moveConvToNamed, { 0: m[1].trim() });
    }
    if (pat.whereAgentRunsCurrent && (m = trimmed.match(/^Where the agent runs,\s*current:\s*(.+)$/i))) {
      return fillTpl(pat.whereAgentRunsCurrent, { 0: lookupTerm(m[1]) });
    }
    if (pat.checkedOutIn && (m = trimmed.match(/^Checked out in\s+(.+)$/i))) {
      return fillTpl(pat.checkedOutIn, { 0: m[1].trim() });
    }
    if (pat.sortFilterConvsActive && (m = trimmed.match(/^Sort and filter conversations\s*\((\d+)\s+active\)$/i))) {
      return fillTpl(pat.sortFilterConvsActive, { 0: m[1] });
    }
    if (pat.controlsPermsForSurface && (m = trimmed.match(/^Controls permissions for\s+(.+?)\s+conversations\.?$/i))) {
      return fillTpl(pat.controlsPermsForSurface, { 0: lookupTerm(m[1]) });
    }
    if (
      pat.configureAgentLocalAndSurface &&
      (m = trimmed.match(/^Configure what the agent can do in local and\s+(.+?)\s+conversations\.?$/i))
    ) {
      return fillTpl(pat.configureAgentLocalAndSurface, { 0: lookupTerm(m[1]) });
    }
    if (pat.blockedSlowEmbedOpenIn && (m = trimmed.match(/^Blocked or slow to embed\.\s*Open it in\s+(.+?)\s+instead\.?$/i))) {
      return fillTpl(pat.blockedSlowEmbedOpenIn, { 0: lookupTerm(m[1]) });
    }
    if (
      pat.sharedControlCalloutBody &&
      (m = trimmed.match(
        /^Pages load without iframe restrictions\.\s*Take control at any time to pause the agent,\s*or open a\s+(.+?)\s+tab when a site needs your personal sign-in or security key\.?$/i
      ))
    ) {
      return fillTpl(pat.sharedControlCalloutBody, { 0: lookupTerm(m[1]) });
    }
    if (
      pat.cantAccessMacPrivacy &&
      (m = trimmed.match(
        /^Can't access\s+"(.+?)"\.\s*macOS privacy settings are blocking Antigravity from this location\.\s*Allow Antigravity in System Settings > Privacy & Security > Files and Folders \(or Full Disk Access\)\.?$/i
      ))
    ) {
      return fillTpl(pat.cantAccessMacPrivacy, { 0: m[1] });
    }
    if (pat.subagentsCount && (m = trimmed.match(/^(\d+)\s+subagents?$/i))) {
      return fillTpl(pat.subagentsCount, { 0: m[1] });
    }
    if (pat.startedSubagents && (m = trimmed.match(/^Started\s+(\d+)\s+subagents?$/i))) {
      return fillTpl(pat.startedSubagents, { 0: m[1] });
    }
    if (pat.startingSubagents && (m = trimmed.match(/^Starting\s+(\d+)\s+subagents?$/i))) {
      return fillTpl(pat.startingSubagents, { 0: m[1] });
    }
    if (pat.waitingOnYouCount && (m = trimmed.match(/^(\d+)\s+waiting on you$/i))) {
      return fillTpl(pat.waitingOnYouCount, { 0: m[1] });
    }
    if (pat.modelsSelectedCount && (m = trimmed.match(/^(\d+)\s+models?\s+selected$/i))) {
      return fillTpl(pat.modelsSelectedCount, { 0: m[1] });
    }

    if (/^(?:Explored|Edited|Ran)\b/i.test(trimmed)) {
      const parts = trimmed.split(/,\s*/);
      const mapped = [];
      for (const p of parts) {
        const loc = translateStepClauseLocalized(p, pat);
        if (!loc) {
          mapped.length = 0;
          break;
        }
        mapped.push(loc);
      }
      if (mapped.length > 0) return mapped.join(pat.stepJoiner || ', ');
    }
    return null;
  }

  function resolveContextOverride(trimmed, el, dictVal, ctxCfg, pat, origParentText) {
    if (!el || typeof el.closest !== 'function' || !ctxCfg) return dictVal;
    if (trimmed === 'Plan' && el.closest('[role="dialog"]') && ctxCfg.dialogPlan) {
      return ctxCfg.dialogPlan;
    }
    if (trimmed === 'Default') {
      if (el.closest('[data-testid="permissions-default-tag"]') && ctxCfg.globalDefault) return ctxCfg.globalDefault;
      if (
        el.closest('[data-testid="permissions-preset-option-default"], [data-testid="permissions-selector-trigger"]') &&
        ctxCfg.permDefault
      ) {
        return ctxCfg.permDefault;
      }
    }
    if (
      trimmed === 'View' &&
      el.closest('button') &&
      !el.closest('[aria-haspopup], [role="menuitem"], [role="menu"], header') &&
      ctxCfg.buttonView
    ) {
      return ctxCfg.buttonView;
    }
    if (trimmed === 'Type' && ctxCfg.promptType) {
      const parentText = el.parentElement ? el.parentElement.textContent || '' : '';
      if (/\band select\b|\/plan\b/i.test(parentText)) return ctxCfg.promptType;
    }
    if (trimmed === 'System' && ctxCfg.themeSystem && el.closest('.agy-card, [role="radiogroup"], [role="listbox"]')) {
      return ctxCfg.themeSystem;
    }
    if (trimmed === 'Free' && ctxCfg.contextFree && el.closest('[data-testid="context-usage-panel"]')) {
      return ctxCfg.contextFree;
    }
    if (trimmed === 'Add' && ctxCfg.aiStudioLeadAdd !== undefined && el.childElementCount > 0) {
      if (/Google AI Studio/i.test(origParentText || el.textContent || '')) {
        return ctxCfg.aiStudioLeadAdd;
      }
    }
    if (trimmed === 'available' && pat && pat.bankedResetAvailable && el.closest('[data-testid="banked-resets-count"]')) {
      return pat.bankedResetAvailable;
    }
    if (
      pat &&
      pat.permSplit &&
      el.childElementCount > 0 &&
      el.closest('[data-testid="ask-question-option-text"], [data-testid="ask-question-option-hover-card"]')
    ) {
      const fullOrig = origParentText || el.textContent || '';
      const ps = pat.permSplit;
      if (trimmed === 'Yes, allow downloads from') {
        if (/in this conversation$/i.test(fullOrig.trim()) && ps.allowDownloadsConvPrefix) return ps.allowDownloadsConvPrefix;
        if (ps.allowDownloadsRunPrefix) return ps.allowDownloadsRunPrefix;
      }
      if (trimmed === 'Yes, always allow downloads from' && ps.alwaysAllowDownloadsPrefix) {
        return ps.alwaysAllowDownloadsPrefix;
      }
      if (trimmed === 'Yes, allow' && /in this conversation$/i.test(fullOrig.trim()) && ps.allowConvPrefix) {
        return ps.allowConvPrefix;
      }
      if (trimmed === 'Yes, always allow' && ps.alwaysAllowPrefix) {
        return ps.alwaysAllowPrefix;
      }
      if (trimmed === "Yes, and always allow '") {
        if (/in this conversation$/i.test(fullOrig.trim()) && ps.andAlwaysAllowConvPrefix) return ps.andAlwaysAllowConvPrefix;
        if (ps.andAlwaysAllowPrefix) return ps.andAlwaysAllowPrefix;
      }
      if (trimmed === "Yes, save rule for '") {
        if (/globally$/i.test(fullOrig.trim()) && ps.saveRuleGlobalPrefix) return ps.saveRuleGlobalPrefix;
        if (ps.saveRuleConvPrefix) return ps.saveRuleConvPrefix;
      }
      if (trimmed === "' in this conversation" && ps.quoteConvSuffix !== undefined) return ps.quoteConvSuffix;
      if (trimmed === "' globally" && ps.quoteGlobalSuffix !== undefined) return ps.quoteGlobalSuffix;
      if (trimmed === "'" && ps.quoteEndSuffix !== undefined) return ps.quoteEndSuffix;
      if (trimmed === 'for this run' && ps.forThisRunSuffix !== undefined) return ps.forThisRunSuffix;
      if (trimmed === 'in this conversation' && ps.inThisConvSuffix !== undefined) return ps.inThisConvSuffix;
    }
    return dictVal;
  }

  function isCandidateUiPhrase(trimmed) {
    if (trimmed.length < 2 || trimmed.length > 180) return false;
    if (RE_LOCALIZED_SCRIPT.test(trimmed) || !RE_ALPHA.test(trimmed)) return false;
    if (KEEP_UNTRANSLATED_EXACT.has(trimmed)) return false;
    if (RE_CANDIDATE_SKIP.test(trimmed) || RE_MODEL_NAME.test(trimmed)) return false;
    if (/^[\W\d_]+$/.test(trimmed)) return false;
    if (/[{}[\];<>`$\\]/.test(trimmed)) return false;
    const docTitlePrefix = String(document.title || '').split(' - ')[0].trim();
    if (docTitlePrefix && trimmed === docTitlePrefix) return false;
    return true;
  }

  window.__AGI18N_BOOT__ = function bootAgI18n(payload) {
    const isSubFrame = window.top !== window;
    const locProto = String(window.location?.protocol || '');
    const locHref = String(window.location?.href || '');
    const isSwarmFrame = locProto === 'plugin:' && /^swarm--/i.test(window.location?.hostname || '');
    const isJetskiIdeFrame = /^https?:\/\/(?:127\.0\.0\.1|localhost):\d+\//i.test(locHref);
    const isVscodeWebviewFrame = locProto === 'vscode-webview:';
    if (isSubFrame && !isSwarmFrame && !isJetskiIdeFrame && !isVscodeWebviewFrame) {
      return;
    }
    const blockAppearanceRow = (isSubFrame && !isJetskiIdeFrame) || isVscodeWebviewFrame;
    if (!payload || typeof payload !== 'object') return;

    const prevRuntime = window.__AGI18N_RUNTIME__;
    const textOrigMap = prevRuntime?.textOrigMap instanceof WeakMap ? prevRuntime.textOrigMap : new WeakMap();
    const untrackedSet = prevRuntime?.untranslated instanceof Set ? prevRuntime.untranslated : new Set();

    if (prevRuntime && typeof prevRuntime.teardown === 'function') {
      prevRuntime.teardown(false);
    }

    const buildId = String(payload.buildId || 'agi18n-1.1.0');
    const locale = String(payload.locale || 'zh-CN');
    const enabled = payload.enabled !== false;
    const syncAiOutputLang = payload.syncAiOutputLang === true;
    const shouldCollect = Boolean(payload.collectUntranslated);
    const dict = Object.assign(Object.create(null), payload.dict || {});
    const lowerMultiWordDict = Object.create(null);
    for (const [dk, dv] of Object.entries(dict)) {
      if (dk.includes(' ') && dk.length >= 4 && dk.length <= 80 && /^[A-Za-z][A-Za-z0-9\s/-]*$/.test(dk)) {
        const lk = dk.toLowerCase();
        if (lowerMultiWordDict[lk] === undefined) lowerMultiWordDict[lk] = dv;
      }
    }
    const localeOptions = Array.isArray(payload.localeOptions) ? payload.localeOptions : [];
    const customExemptSet = new Set(Array.isArray(payload.customExemptions) ? payload.customExemptions : []);
    for (const ex of KEEP_UNTRANSLATED_EXACT) untrackedSet.delete(ex);
    for (const ex of customExemptSet) untrackedSet.delete(ex);
    const ctxOverrides = payload.contextOverrides || {};
    const patterns = payload.patterns || null;
    let skipCache = new WeakMap();
    const dynamicCache = new Map();
    const DYNAMIC_CACHE_LIMIT = 4096;

    let observer = null;
    let subObserver = null;
    let observedSubBody = null;
    let subFrameLoadTarget = null;
    let subFrameLoadListener = null;
    let rafId = 0;
    let timerId = 0;
    let clickRafId = 0;
    let clickTimerId = 0;
    let outsideMenuListener = null;
    let nativeMenuTriggerListener = null;
    let nativeMenuKeyListener = null;
    let menuHookTimerId = 0;
    let menuHookActive = false;
    const dirtyNodes = new Set();
    const hasOwn = Object.prototype.hasOwnProperty;
    const hasNativeContextMenu = typeof window.electronNative?.showContextMenu === 'function';
    const origArrayMap = window.__AGI18N_ORIG_ARRAY_MAP__ || Array.prototype.map;
    window.__AGI18N_ORIG_ARRAY_MAP__ = origArrayMap;

    window.__AGI18N_PENDING_LOCALE__ = '';

    function closeLanguagePopover() {
      const pop = document.getElementById('agi18n-language-popover');
      if (pop) pop.remove();
      const btn = document.getElementById('agi18n-language-trigger');
      if (btn) btn.setAttribute('aria-expanded', 'false');
    }

    function requestLocaleSwitch(nextLocale) {
      closeLanguagePopover();
      if (!nextLocale) return;
      if (typeof window.__agi18n_switch_locale === 'function') {
        try {
          window.__agi18n_switch_locale(nextLocale);
          return;
        } catch {}
      }
      window.__AGI18N_PENDING_LOCALE__ = nextLocale;
    }

    function readOriginalText(el) {
      if (!el) return '';
      let out = '';
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      while (walker.nextNode()) {
        const tn = walker.currentNode;
        const saved = textOrigMap.get(tn);
        out += saved ? saved.original : tn.nodeValue || '';
      }
      return out.trim();
    }

    function findAppearanceTargetCard() {
      const cards = Array.from(document.querySelectorAll('.agy-card')).filter(
        (c) => c.id !== 'agi18n-ide-appearance-card'
      );

      // 1. Insiders & modern layout: section with <h3> "Appearance" wrapping .agy-card (Theme / Contrast / Font / Font size)
      for (const card of cards) {
        const sec = card.closest('.space-y-2');
        const h3 = sec ? sec.querySelector('h3') : null;
        if (h3 && readOriginalText(h3) === 'Appearance') {
          document.getElementById('agi18n-ide-appearance-sec')?.remove();
          return card;
        }
      }

      // 2. Fallback: card containing Theme + Font rows, or theme-preset selector on Stable
      for (const card of cards) {
        if (card.querySelector('[id^="theme-preset-label-"]')) {
          document.getElementById('agi18n-ide-appearance-sec')?.remove();
          return card;
        }
        const rowTitles = Array.from(card.querySelectorAll(':scope > div span:first-child')).map((s) => readOriginalText(s));
        if (rowTitles.includes('Theme') && (rowTitles.includes('Font') || rowTitles.includes('Font size') || rowTitles.includes('Font Size'))) {
          document.getElementById('agi18n-ide-appearance-sec')?.remove();
          return card;
        }
      }

      // 3. Antigravity IDE standalone settings: Theme is delegated to VS Code host, so <h2> "Appearance" has no Theme card
      const appH2 = Array.from(document.querySelectorAll('h2')).find((h) => readOriginalText(h) === 'Appearance');
      if (appH2) {
        const panel = appH2.closest('.max-w-2xl') || appH2.parentElement?.parentElement?.parentElement?.parentElement;
        const sectionsWrap =
          panel?.querySelector(':scope > .flex.flex-col.gap-8') ||
          (panel && panel.children.length > 1 ? panel.children[1] : null);
        if (sectionsWrap) {
          let ideSec = document.getElementById('agi18n-ide-appearance-sec');
          let ideCard = document.getElementById('agi18n-ide-appearance-card');
          let ideH3 = document.getElementById('agi18n-ide-appearance-h3');
          if (!ideSec || !ideCard || !ideH3) {
            if (ideSec) ideSec.remove();
            ideSec = document.createElement('div');
            ideSec.id = 'agi18n-ide-appearance-sec';
            ideSec.setAttribute('data-agi18n-ignore', 'true');
            ideSec.className = 'space-y-2';

            const hdrOuter = document.createElement('div');
            hdrOuter.className = 'flex flex-col gap-1';
            const hdrRow = document.createElement('div');
            hdrRow.className = 'flex items-center justify-between';
            const hdrInner = document.createElement('div');
            hdrInner.className = 'flex items-center gap-1.5';
            ideH3 = document.createElement('h3');
            ideH3.id = 'agi18n-ide-appearance-h3';
            ideH3.className = 'm-0 font-medium';
            hdrInner.appendChild(ideH3);
            hdrRow.appendChild(hdrInner);
            hdrOuter.appendChild(hdrRow);

            const cardWrap = document.createElement('div');
            ideCard = document.createElement('div');
            ideCard.id = 'agi18n-ide-appearance-card';
            ideCard.className =
              'agy-card bg-transparent rounded-xl border border-border overflow-hidden divide-y divide-border';
            cardWrap.appendChild(ideCard);

            ideSec.appendChild(hdrOuter);
            ideSec.appendChild(cardWrap);
            sectionsWrap.insertBefore(ideSec, sectionsWrap.firstChild);
          } else if (ideSec.parentElement !== sectionsWrap) {
            sectionsWrap.insertBefore(ideSec, sectionsWrap.firstChild);
          }
          const uiCopy = LANG_UI_LABELS[locale] || LANG_UI_LABELS.en;
          ideH3.textContent = enabled ? dict.Appearance || uiCopy.title : 'Appearance';
          return ideCard;
        }
      }

      return null;
    }

    function ensureAppearanceLanguageRow() {
      if (blockAppearanceRow || localeOptions.length === 0) return;
      const themeCard = findAppearanceTargetCard();
      if (!themeCard) {
        closeLanguagePopover();
        return;
      }

      const uiCopy = LANG_UI_LABELS[locale] || LANG_UI_LABELS.en;
      const currentOpt = localeOptions.find((o) => o.code === locale) || localeOptions[0];

      let row = document.getElementById('agi18n-language-row');
      if (!row) {
        row = document.createElement('div');
        row.id = 'agi18n-language-row';
        row.setAttribute('data-agi18n-ignore', 'true');
        row.className = 'py-2 px-3 w-full bg-transparent flex justify-between gap-4 items-center';
        themeCard.insertBefore(row, themeCard.firstChild);
      } else if (row.parentElement !== themeCard) {
        themeCard.insertBefore(row, themeCard.firstChild);
      }

      if (row.getAttribute('data-rendered-build') === buildId) return;
      row.setAttribute('data-rendered-build', buildId);

      row.innerHTML = '';
      const leftCol = document.createElement('div');
      leftCol.className = 'flex-1 flex flex-col gap-0.5';
      const titleWrap = document.createElement('div');
      titleWrap.className = 'flex items-center gap-1.5';
      const titleSpan = document.createElement('span');
      titleSpan.textContent = uiCopy.title;
      titleWrap.appendChild(titleSpan);
      const descSpan = document.createElement('span');
      descSpan.className = 'text-sm text-muted-foreground whitespace-pre-wrap';
      descSpan.textContent = uiCopy.desc;
      leftCol.appendChild(titleWrap);
      leftCol.appendChild(descSpan);

      const rightCol = document.createElement('div');
      rightCol.className = 'shrink-0 relative';
      const triggerBtn = document.createElement('button');
      triggerBtn.id = 'agi18n-language-trigger';
      triggerBtn.type = 'button';
      triggerBtn.setAttribute('role', 'combobox');
      triggerBtn.setAttribute('aria-expanded', 'false');
      triggerBtn.className =
        'agy-select-trigger appearance-none px-2.5 py-1 bg-secondary text-secondary-foreground hover:text-foreground rounded-md border-none cursor-pointer flex items-center gap-2 justify-between min-w-[185px]';

      const valSpan = document.createElement('span');
      valSpan.className = 'truncate';
      valSpan.textContent = currentOpt.label;

      const arrowSvg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      arrowSvg.setAttribute('width', '16');
      arrowSvg.setAttribute('height', '16');
      arrowSvg.setAttribute('viewBox', '0 -960 960 960');
      arrowSvg.setAttribute('fill', 'currentColor');
      arrowSvg.setAttribute('aria-hidden', 'true');
      arrowSvg.setAttribute('class', 'w-3 h-3 shrink-0 opacity-70 ml-1');
      const pathEl = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      pathEl.setAttribute('d', 'M480-344 240-584l56-56 184 184 184-184 56 56-240 240Z');
      arrowSvg.appendChild(pathEl);

      triggerBtn.appendChild(valSpan);
      triggerBtn.appendChild(arrowSvg);
      rightCol.appendChild(triggerBtn);
      row.appendChild(leftCol);
      row.appendChild(rightCol);

      triggerBtn.addEventListener('click', (ev) => {
        ev.stopPropagation();
        const existingPop = document.getElementById('agi18n-language-popover');
        if (existingPop) {
          closeLanguagePopover();
          return;
        }
        triggerBtn.setAttribute('aria-expanded', 'true');
        const rect = triggerBtn.getBoundingClientRect();
        const pop = document.createElement('div');
        pop.id = 'agi18n-language-popover';
        pop.setAttribute('data-agi18n-ignore', 'true');
        pop.setAttribute('role', 'listbox');
        Object.assign(pop.style, {
          position: 'fixed',
          top: `${Math.max(8, Math.min(window.innerHeight - 350, rect.bottom + 4))}px`,
          left: `${Math.max(8, rect.right - 244)}px`,
          width: '244px',
          maxHeight: '340px',
          display: 'flex',
          flexDirection: 'column',
          overflow: 'hidden',
          zIndex: '2147483647',
          background: 'var(--background, #1f1f22)',
          color: 'var(--foreground, #f4f4f5)',
          border: '1px solid var(--border, rgba(128,128,128,0.28))',
          borderRadius: '8px',
          boxShadow: '0 10px 28px rgba(0, 0, 0, 0.28)'
        });

        const listWrap = document.createElement('div');
        Object.assign(listWrap.style, {
          overflowY: 'auto',
          flex: '1',
          padding: '4px'
        });

        for (const opt of localeOptions) {
          const item = document.createElement('button');
          item.type = 'button';
          item.setAttribute('role', 'option');
          item.setAttribute('aria-selected', String(opt.code === locale));
          item.className =
            'w-full px-2.5 py-1.5 rounded-md border-none bg-transparent hover:bg-secondary text-left cursor-pointer flex items-center justify-between text-sm transition-colors';
          item.style.color = 'inherit';

          const labelNode = document.createElement('span');
          labelNode.className = 'truncate';
          labelNode.textContent = opt.label;
          item.appendChild(labelNode);

          if (opt.code === locale) {
            const checkNode = document.createElement('span');
            checkNode.textContent = '✓';
            checkNode.style.opacity = '0.85';
            item.appendChild(checkNode);
          }

          item.addEventListener('click', (e) => {
            e.stopPropagation();
            requestLocaleSwitch(opt.code);
          });
          listWrap.appendChild(item);
        }

        pop.appendChild(listWrap);
        document.body.appendChild(pop);
      });

      let aiRow = document.getElementById('agi18n-ai-lang-row');
      if (!aiRow) {
        aiRow = document.createElement('div');
        aiRow.id = 'agi18n-ai-lang-row';
        aiRow.setAttribute('data-agi18n-ignore', 'true');
        aiRow.className = 'py-2 px-3 w-full bg-transparent flex justify-between gap-4 items-center';
      }
      if (aiRow.parentElement !== themeCard || row.nextSibling !== aiRow) {
        themeCard.insertBefore(aiRow, row.nextSibling);
      }
      if (aiRow.getAttribute('data-rendered-build') !== buildId) {
        aiRow.setAttribute('data-rendered-build', buildId);
        aiRow.innerHTML = '';

        const aiLeft = document.createElement('div');
        aiLeft.className = 'flex-1 flex flex-col gap-0.5';
        const aiTitleSpan = document.createElement('span');
        aiTitleSpan.textContent = uiCopy.aiTitle || LANG_UI_LABELS.en.aiTitle;
        const aiDescSpan = document.createElement('span');
        aiDescSpan.className = 'text-sm text-muted-foreground whitespace-pre-wrap';
        aiDescSpan.textContent = uiCopy.aiDesc || LANG_UI_LABELS.en.aiDesc;
        aiLeft.appendChild(aiTitleSpan);
        aiLeft.appendChild(aiDescSpan);

        const aiRight = document.createElement('div');
        aiRight.className = 'shrink-0 flex items-center';
        const toggleBtn = document.createElement('button');
        toggleBtn.id = 'agi18n-ai-lang-switch';
        toggleBtn.type = 'button';
        toggleBtn.setAttribute('role', 'switch');
        toggleBtn.setAttribute('aria-checked', String(syncAiOutputLang));
        Object.assign(toggleBtn.style, {
          width: '38px',
          height: '21px',
          borderRadius: '999px',
          border: '1px solid rgba(128,128,128,0.32)',
          background: syncAiOutputLang ? '#3b82f6' : 'rgba(128,128,128,0.28)',
          position: 'relative',
          cursor: 'pointer',
          padding: '0',
          transition: 'background 0.16s ease'
        });
        const knob = document.createElement('span');
        Object.assign(knob.style, {
          position: 'absolute',
          top: '2px',
          left: syncAiOutputLang ? '19px' : '2px',
          width: '15px',
          height: '15px',
          borderRadius: '50%',
          background: '#ffffff',
          transition: 'left 0.16s ease',
          boxShadow: '0 1px 3px rgba(0,0,0,0.3)'
        });
        toggleBtn.appendChild(knob);
        toggleBtn.addEventListener('click', (ev) => {
          ev.stopPropagation();
          requestLocaleSwitch(syncAiOutputLang ? '__ai_lang__:off' : '__ai_lang__:on');
        });
        aiRight.appendChild(toggleBtn);
        aiRow.appendChild(aiLeft);
        aiRow.appendChild(aiRight);
      }
    }

    function syncCustomStyle(cssText) {
      const existing = document.getElementById('agi18n-custom-css');
      if (!enabled || !cssText || !cssText.trim()) {
        if (existing) existing.remove();
        return;
      }
      const styleEl = existing || document.createElement('style');
      styleEl.id = 'agi18n-custom-css';
      if (styleEl.textContent !== cssText) styleEl.textContent = cssText;
      if (!styleEl.parentNode && document.head) document.head.appendChild(styleEl);
    }

    function restoreElementAttrs(el) {
      if (!el || el.nodeType !== 1 || typeof el.getAttribute !== 'function') return;
      for (const attr of ['title', 'placeholder', 'aria-label']) {
        const origKey = `data-agi18n-orig-${attr}`;
        const lastKey = `data-agi18n-last-${attr}`;
        const origVal = el.getAttribute(origKey);
        if (origVal !== null) {
          const lastVal = el.getAttribute(lastKey);
          if (el.getAttribute(attr) === lastVal) el.setAttribute(attr, origVal);
          el.removeAttribute(origKey);
          el.removeAttribute(lastKey);
        }
      }
    }

    function restoreDom(root = document.body) {
      if (!root) return;
      if (root.nodeType === 3) {
        const saved = textOrigMap.get(root);
        if (saved) {
          if (root.nodeValue === saved.translated) root.nodeValue = saved.original;
          textOrigMap.delete(root);
        }
        return;
      }
      if (root.nodeType === 1) {
        restoreElementAttrs(root);
      }
      const docRef = root.ownerDocument || document;
      const walker = docRef.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      while (walker.nextNode()) {
        const tNode = walker.currentNode;
        const saved = textOrigMap.get(tNode);
        if (saved) {
          if (tNode.nodeValue === saved.translated) tNode.nodeValue = saved.original;
          textOrigMap.delete(tNode);
        }
      }
      const attrTargets = root.querySelectorAll
        ? root.querySelectorAll('[data-agi18n-orig-title], [data-agi18n-orig-placeholder], [data-agi18n-orig-aria-label]')
        : [];
      for (const el of attrTargets) {
        restoreElementAttrs(el);
      }
    }

    function isInsideNotificationToast(el) {
      let cur = el;
      for (let depth = 0; cur && depth < 7; depth++, cur = cur.parentElement) {
        if (typeof cur.getAttribute === 'function') {
          const role = cur.getAttribute('role');
          if (role === 'status' || role === 'alert') return true;
        }
        if (typeof cur.querySelector === 'function' && cur.children && cur.children.length <= 5) {
          if (
            cur.querySelector(
              '[aria-label="Dismiss notification"], [data-agi18n-orig-aria-label="Dismiss notification"]'
            )
          ) {
            return true;
          }
        }
      }
      return false;
    }

    function isSkippedElement(el) {
      if (!el || el.nodeType !== 1) return true;
      const cached = skipCache.get(el);
      if (cached !== undefined) return cached;
      let skip = false;
      if (el.closest(HARD_SKIP_CONTAINER_SEL)) {
        skip = true;
      } else if (el.closest(MARKDOWN_CONTAINER_SEL)) {
        skip = !isInsideNotificationToast(el);
      }
      if (el.isConnected) skipCache.set(el, skip);
      return skip;
    }

    function recordUntranslated(trimmed, contextEl) {
      if (!shouldCollect || untrackedSet.size >= 300) return;
      if (customExemptSet.has(trimmed)) return;
      if (contextEl && typeof contextEl.closest === 'function' && contextEl.closest(SKIP_COLLECT_CONTAINER_SEL)) return;
      if (isCandidateUiPhrase(trimmed)) untrackedSet.add(trimmed);
    }

    function isBlockedByControlScope(trimmed, contextEl) {
      if (!contextEl || typeof contextEl.closest !== 'function') return false;
      if (MENU_ONLY_LABELS.has(trimmed) && !contextEl.closest(MENU_SCOPE_SEL)) return true;
      if (CONTROL_ONLY_LABELS.has(trimmed) && !contextEl.closest(CONTROL_SCOPE_SEL)) return true;
      return false;
    }

    function lookupDynamicCached(trimmed) {
      if (dynamicCache.has(trimmed)) {
        return dynamicCache.get(trimmed);
      }
      const res = translateDynamicPattern(trimmed, patterns, dict, lowerMultiWordDict, locale);
      if (dynamicCache.size >= DYNAMIC_CACHE_LIMIT) {
        const oldestKey = dynamicCache.keys().next().value;
        if (oldestKey !== undefined) dynamicCache.delete(oldestKey);
      }
      dynamicCache.set(trimmed, res);
      return res;
    }

    function readElementOriginalText(el) {
      if (!el || !el.childNodes) return '';
      let out = '';
      for (let i = 0; i < el.childNodes.length; i++) {
        const c = el.childNodes[i];
        if (c.nodeType === 3) {
          const rec = textOrigMap.get(c);
          out += rec && rec.translated === c.nodeValue ? rec.original : c.nodeValue || '';
        } else {
          out += c.textContent || '';
        }
      }
      return out;
    }

    function translateRawString(raw, contextEl) {
      if (!raw) return null;
      const trimmed = raw.trim();
      if (!trimmed || KEEP_UNTRANSLATED_EXACT.has(trimmed) || customExemptSet.has(trimmed)) return null;
      if (isBlockedByControlScope(trimmed, contextEl)) return null;
      if (
        contextEl &&
        typeof contextEl.closest === 'function' &&
        !/\s/.test(trimmed) &&
        contextEl.closest(PROTECTED_ENTITY_NAME_SEL)
      ) {
        return null;
      }

      let baseLookup = dict[trimmed];
      if (typeof baseLookup !== 'string' && trimmed.includes('’')) {
        baseLookup = dict[trimmed.replace(/’/g, "'")];
      }
      if (typeof baseLookup !== 'string' && trimmed.includes(' ') && trimmed.length >= 4 && trimmed.length <= 80) {
        baseLookup = lowerMultiWordDict[trimmed.toLowerCase()];
      }
      const origParentText =
        contextEl && contextEl.childElementCount > 0 ? readElementOriginalText(contextEl) : '';
      let hit = resolveContextOverride(trimmed, contextEl, baseLookup, ctxOverrides, patterns, origParentText);
      if (typeof hit !== 'string' && trimmed.endsWith('.')) {
        const withoutDot = trimmed.slice(0, -1);
        const base = dict[withoutDot] || (withoutDot.includes(' ') ? lowerMultiWordDict[withoutDot.toLowerCase()] : undefined);
        if (typeof base === 'string') {
          const dotChar = locale.startsWith('zh') || locale === 'ja' ? '。' : '.';
          hit = base.endsWith(dotChar) ? base : `${base}${dotChar}`;
        }
      }
      if (typeof hit === 'string') {
        untrackedSet.delete(trimmed);
        if (hit === '') return '';
        if (/^[,，。、;:]/.test(hit)) return raw.trimStart().replace(trimmed, () => hit);
        if (contextEl && contextEl.childElementCount > 0 && /^(?:zh|ja|ko)/.test(locale)) return hit;
        const keepInlineSpace = Boolean(contextEl && contextEl.childElementCount > 0 && !/^(?:zh|ja|ko)/.test(locale));
        if (!keepInlineSpace && RE_LOCALIZED_SCRIPT.test(hit) && RE_PURE_ASCII_WORDS.test(raw)) return hit;
        return raw.replace(trimmed, () => hit);
      }

      if (!RE_ALPHA.test(trimmed)) return null;
      const dyn = lookupDynamicCached(trimmed);
      if (typeof dyn === 'string') {
        untrackedSet.delete(trimmed);
        return raw.replace(trimmed, () => dyn);
      }

      recordUntranslated(trimmed, contextEl);
      return null;
    }

    function processTextNode(node) {
      const cur = node.nodeValue;
      const rec = textOrigMap.get(node);
      if (!cur && !rec) return;
      if (rec && rec.translated === cur && rec.buildId === buildId) return;

      const sourceRaw = rec && rec.translated === cur ? rec.original : cur;
      const next = translateRawString(sourceRaw, node.parentElement);
      if (typeof next === 'string') {
        textOrigMap.set(node, { original: sourceRaw, translated: next, buildId });
        if (node.nodeValue !== next) node.nodeValue = next;
      } else if (rec) {
        if (rec.translated === cur) node.nodeValue = sourceRaw;
        textOrigMap.delete(node);
      }
    }

    function processElementAttributes(el) {
      if (!el || el.nodeType !== 1) return;
      if ((el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') && el.closest(SKIP_FORM_PARENT_SEL)) return;

      for (const attr of ['title', 'placeholder', 'aria-label']) {
        const cur = el.getAttribute(attr);
        const origKey = `data-agi18n-orig-${attr}`;
        const lastKey = `data-agi18n-last-${attr}`;
        const verProp = `__agi18n_ver_${attr}`;
        if (!cur) continue;
        if (attr === 'aria-label' && PROTECTED_ARIA_LABELS.has(cur.trim())) continue;

        const savedOrig = el.getAttribute(origKey);
        const savedLast = el.getAttribute(lastKey);
        if (savedOrig !== null && savedLast === cur && el[verProp] === buildId) continue;

        const sourceVal = savedOrig !== null && savedLast === cur ? savedOrig : cur;
        const nextVal = translateRawString(sourceVal, el);
        if (typeof nextVal === 'string') {
          el.setAttribute(origKey, sourceVal);
          el.setAttribute(lastKey, nextVal);
          el[verProp] = buildId;
          if (cur !== nextVal) el.setAttribute(attr, nextVal);
        } else if (savedOrig !== null) {
          if (savedLast === cur) el.setAttribute(attr, savedOrig);
          el.removeAttribute(origKey);
          el.removeAttribute(lastKey);
          el[verProp] = buildId;
        }
      }
    }

    function isMultiTextLeaf(el) {
      if (!el || el.nodeType !== 1 || el.childElementCount !== 0) return false;
      const nodes = el.childNodes;
      if (!nodes || nodes.length < 2 || nodes.length > 6) return false;
      for (let i = 0; i < nodes.length; i++) {
        if (nodes[i].nodeType !== 3) return false;
      }
      return true;
    }

    function processMultiTextLeaf(el) {
      const nodes = el.childNodes;
      const len = nodes.length;
      let allCurrent = true;
      for (let i = 0; i < len; i++) {
        const rec = textOrigMap.get(nodes[i]);
        if (!rec || !rec.coalesced || rec.buildId !== buildId || rec.translated !== nodes[i].nodeValue) {
          allCurrent = false;
          break;
        }
      }
      if (allCurrent) return true;

      const parts = new Array(len);
      for (let i = 0; i < len; i++) {
        const tn = nodes[i];
        const rec = textOrigMap.get(tn);
        parts[i] = rec && rec.translated === tn.nodeValue ? rec.original : tn.nodeValue || '';
      }

      const combinedRaw = parts.join('');
      const combinedNext = translateRawString(combinedRaw, el);
      if (typeof combinedNext === 'string') {
        for (let i = 0; i < len; i++) {
          const tn = nodes[i];
          const targetVal = i === 0 ? combinedNext : '';
          textOrigMap.set(tn, { original: parts[i], translated: targetVal, buildId, coalesced: true });
          if (tn.nodeValue !== targetVal) tn.nodeValue = targetVal;
        }
        return true;
      }

      for (let i = 0; i < len; i++) {
        const tn = nodes[i];
        const rec = textOrigMap.get(tn);
        if (rec && rec.coalesced) {
          if (rec.translated === tn.nodeValue) tn.nodeValue = parts[i];
          textOrigMap.delete(tn);
        }
      }
      return false;
    }

    function walkAndLocalize(root) {
      if (!root || !enabled) return;
      if (root.nodeType === 3) {
        const parent = root.parentElement;
        if (parent) {
          if (isSkippedElement(parent)) {
            if (textOrigMap.has(root)) restoreDom(root);
          } else {
            if (isMultiTextLeaf(parent) && processMultiTextLeaf(parent)) return;
            processTextNode(root);
          }
        }
        return;
      }
      if (root.nodeType !== 1) return;
      if (isSkippedElement(root)) {
        if (root.tagName === 'INPUT' || root.tagName === 'TEXTAREA') {
          processElementAttributes(root);
        } else {
          restoreDom(root);
        }
        return;
      }

      processElementAttributes(root);
      if (isMultiTextLeaf(root) && processMultiTextLeaf(root)) return;

      const docRef = root.ownerDocument || document;
      const walker = docRef.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
        acceptNode(node) {
          if (node.nodeType === 1) {
            if (isSkippedElement(node)) {
              if (node.tagName === 'INPUT' || node.tagName === 'TEXTAREA') {
                processElementAttributes(node);
              } else {
                restoreDom(node);
              }
              return NodeFilter.FILTER_REJECT;
            }
            processElementAttributes(node);
            if (isMultiTextLeaf(node) && processMultiTextLeaf(node)) return NodeFilter.FILTER_REJECT;
            return NodeFilter.FILTER_SKIP;
          }
          return NodeFilter.FILTER_ACCEPT;
        }
      });

      while (walker.nextNode()) processTextNode(walker.currentNode);
    }

    function flushDirtyQueue() {
      rafId = 0;
      ensureAppearanceLanguageRow();
      if (!enabled || dirtyNodes.size === 0) {
        dirtyNodes.clear();
        return;
      }
      if (dirtyNodes.size > 240) {
        dirtyNodes.clear();
        if (!document.hidden && document.body) walkAndLocalize(document.body);
        return;
      }
      const snapshot = Array.from(dirtyNodes);
      dirtyNodes.clear();
      for (const n of snapshot) {
        if (n && n.isConnected) walkAndLocalize(n);
      }
    }

    function scheduleFlush() {
      if (document.hidden) {
        if (!timerId) {
          timerId = setTimeout(() => {
            timerId = 0;
            flushDirtyQueue();
          }, 300);
        }
        return;
      }
      if (!rafId) {
        rafId = requestAnimationFrame(flushDirtyQueue);
      }
      if (!timerId) {
        timerId = setTimeout(() => {
          timerId = 0;
          flushDirtyQueue();
        }, 90);
      }
    }

    function schedulePostClickAppearanceCheck() {
      if (!clickRafId) {
        clickRafId = requestAnimationFrame(() => {
          clickRafId = 0;
          ensureAppearanceLanguageRow();
        });
      }
      if (clickTimerId) clearTimeout(clickTimerId);
      clickTimerId = setTimeout(() => {
        clickTimerId = 0;
        ensureAppearanceLanguageRow();
      }, 90);
    }

    function isNativeMenuDescriptorEntry(item) {
      if (!item || typeof item !== 'object' || item.constructor !== Object) return false;
      if (item.type === 'separator') return true;
      if ('$$typeof' in item) return false;
      if (!hasOwn.call(item, 'accelerator')) return false;
      if (typeof item.label !== 'string' && item.label !== undefined) return false;
      return (
        (hasOwn.call(item, 'checked') && hasOwn.call(item, 'disabled') && !('onClick' in item)) ||
        (hasOwn.call(item, 'click') && hasOwn.call(item, 'enabled') && typeof item.click === 'function')
      );
    }

    function localizeNativeMenuArray(arr, seen) {
      if (!Array.isArray(arr) || arr.length === 0 || arr.length > 80) return arr;
      if (seen.has(arr)) return arr;
      let probe = null;
      for (let i = 0; i < arr.length; i++) {
        const cand = arr[i];
        if (!cand || typeof cand !== 'object' || cand.constructor !== Object) return arr;
        if (cand.type === 'separator') continue;
        probe = cand;
        break;
      }
      if (!probe || !isNativeMenuDescriptorEntry(probe)) return arr;
      seen.add(arr);
      for (let i = 0; i < arr.length; i++) {
        const entry = arr[i];
        if (!entry || !isNativeMenuDescriptorEntry(entry)) continue;
        if (Array.isArray(entry.submenu) && entry.submenu.length > 0) {
          localizeNativeMenuArray(entry.submenu, seen);
        }
        if (typeof entry.label === 'string' && entry.label) {
          const itemId = entry.id ? String(entry.id) : '';
          if (itemId && SKIP_NATIVE_MENU_ID_RE.test(itemId)) continue;
          const next = translateRawString(entry.label, null);
          if (typeof next === 'string' && next) {
            entry.label = next;
          }
        }
      }
      return arr;
    }

    const seenMenuArrays = new WeakSet();
    const patchedArrayMap = function map(callback, thisArg) {
      const res = origArrayMap.call(this, callback, thisArg);
      if (!enabled || !Array.isArray(res) || res.length === 0 || res.length > 80) return res;
      return localizeNativeMenuArray(res, seenMenuArrays);
    };

    function disarmNativeMenuHook() {
      if (menuHookTimerId) {
        clearTimeout(menuHookTimerId);
        menuHookTimerId = 0;
      }
      if (menuHookActive) {
        menuHookActive = false;
        if (Array.prototype.map === patchedArrayMap) {
          Object.defineProperty(Array.prototype, 'map', {
            value: origArrayMap,
            writable: true,
            configurable: true,
            enumerable: false
          });
        }
      }
    }

    function armNativeMenuHook() {
      if (!enabled || !hasNativeContextMenu) return;
      if (!menuHookActive) {
        menuHookActive = true;
        Object.defineProperty(Array.prototype, 'map', {
          value: patchedArrayMap,
          writable: true,
          configurable: true,
          enumerable: false
        });
      }
      if (menuHookTimerId) clearTimeout(menuHookTimerId);
      menuHookTimerId = setTimeout(disarmNativeMenuHook, 160);
    }

    function countSubtreeNodesUpTo(node, limit = 24) {
      if (!node) return 0;
      if (node.nodeType === 3) return 1;
      if (node.nodeType !== 1) return 0;
      let count = 0;
      const stack = [node];
      while (stack.length > 0) {
        const cur = stack.pop();
        if (++count > limit) return -1;
        const kids = cur.childNodes;
        if (kids && kids.length) {
          for (let i = 0; i < kids.length; i++) {
            const c = kids[i];
            if (c && (c.nodeType === 1 || c.nodeType === 3)) stack.push(c);
          }
        }
      }
      return count;
    }

    function bindObserverCallback(mutations) {
      let sawElementAdd = false;
      for (const m of mutations) {
        if (m.type === 'characterData') {
          if (enabled) dirtyNodes.add(m.target);
        } else if (m.type === 'attributes') {
          if (m.attributeName === 'contenteditable' || m.attributeName === 'data-agi18n-ignore') {
            skipCache = new WeakMap();
            if (enabled && m.target) dirtyNodes.add(m.target);
          } else if (enabled) {
            processElementAttributes(m.target);
          }
        } else if (m.type === 'childList') {
          for (const added of m.addedNodes) {
            if (added.nodeType === 1) sawElementAdd = true;
            if (enabled && (added.nodeType === 1 || added.nodeType === 3)) dirtyNodes.add(added);
          }
        }
      }

      // Synchronously localize small incremental updates inside the MutationObserver microtask
      // (before browser paint) to eliminate 1-frame English-to-localized flicker on timers & live cards.
      if (enabled && !document.hidden && dirtyNodes.size > 0 && dirtyNodes.size <= 40) {
        let syncBudget = 80;
        let flushedSync = false;
        for (const n of Array.from(dirtyNodes)) {
          if (!n || !n.isConnected) {
            dirtyNodes.delete(n);
            continue;
          }
          const subCount = countSubtreeNodesUpTo(n, 24);
          if (subCount > 0 && subCount <= syncBudget) {
            dirtyNodes.delete(n);
            walkAndLocalize(n);
            syncBudget -= subCount;
            flushedSync = true;
          }
        }
        if (flushedSync) {
          if (observer && typeof observer.takeRecords === 'function') observer.takeRecords();
          if (subObserver && typeof subObserver.takeRecords === 'function') subObserver.takeRecords();
        }
      }

      if (dirtyNodes.size > 0 || sawElementAdd) scheduleFlush();
    }

    function getObserveOptions() {
      return enabled
        ? {
            childList: true,
            subtree: true,
            characterData: true,
            attributes: true,
            attributeFilter: ['title', 'placeholder', 'aria-label', 'contenteditable', 'data-agi18n-ignore']
          }
        : {
            childList: true,
            subtree: true
          };
    }

    function localizeSameOriginWebviewChild() {
      if (!isVscodeWebviewFrame) return;
      try {
        const sub = document.getElementById('active-frame');
        if (sub && sub !== subFrameLoadTarget) {
          if (subFrameLoadTarget && subFrameLoadListener) {
            subFrameLoadTarget.removeEventListener('load', subFrameLoadListener);
          }
          subFrameLoadTarget = sub;
          subFrameLoadListener = () => localizeSameOriginWebviewChild();
          sub.addEventListener('load', subFrameLoadListener);
        }
        const subBody = sub?.contentDocument?.body;
        if (!subBody) return;
        if (!enabled) {
          restoreDom(subBody);
        } else {
          walkAndLocalize(subBody);
          if (subBody !== observedSubBody) {
            if (subObserver) subObserver.disconnect();
            subObserver = new MutationObserver(bindObserverCallback);
            subObserver.observe(subBody, getObserveOptions());
            observedSubBody = subBody;
          }
        }
      } catch {}
    }

    function mount() {
      syncCustomStyle(payload.customCss || '');
      if (!enabled && document.body) {
        restoreDom(document.body);
      } else if (enabled && document.body) {
        walkAndLocalize(document.body);
      }
      localizeSameOriginWebviewChild();
      ensureAppearanceLanguageRow();

      if (enabled && hasNativeContextMenu) {
        nativeMenuTriggerListener = (ev) => {
          if (ev.type === 'contextmenu' || ev.button === 2) {
            armNativeMenuHook();
            return;
          }
          const rawTarget = ev.target;
          const targetEl = rawTarget && rawTarget.nodeType === 1 ? rawTarget : rawTarget?.parentElement || null;
          if (targetEl && targetEl.closest('button, [role="button"], [aria-haspopup], a[href]')) {
            armNativeMenuHook();
          }
        };
        nativeMenuKeyListener = (ev) => {
          if (ev.key === 'ContextMenu' || (ev.shiftKey && ev.key === 'F10')) {
            armNativeMenuHook();
          }
        };
        window.addEventListener('contextmenu', nativeMenuTriggerListener, true);
        window.addEventListener('mousedown', nativeMenuTriggerListener, true);
        window.addEventListener('click', nativeMenuTriggerListener, true);
        window.addEventListener('keydown', nativeMenuKeyListener, true);
      }

      if (document.body) {
        outsideMenuListener = (ev) => {
          const rawTarget = ev.target;
          const targetEl = rawTarget && rawTarget.nodeType === 1 ? rawTarget : rawTarget?.parentElement || null;
          const pop = document.getElementById('agi18n-language-popover');
          const trig = document.getElementById('agi18n-language-trigger');
          if (pop && (!targetEl || !pop.contains(targetEl)) && (!trig || !targetEl || !trig.contains(targetEl))) {
            closeLanguagePopover();
          }
          if (targetEl && (!pop || !pop.contains(targetEl)) && targetEl.closest('button, [role="tab"], [role="button"]')) {
            schedulePostClickAppearanceCheck();
          }
        };
        document.addEventListener('click', outsideMenuListener, true);

        observer = new MutationObserver(bindObserverCallback);
        observer.observe(document.body, getObserveOptions());
      }
    }

    function teardown(fullUninstall = true) {
      disarmNativeMenuHook();
      if (nativeMenuTriggerListener) {
        window.removeEventListener('contextmenu', nativeMenuTriggerListener, true);
        window.removeEventListener('mousedown', nativeMenuTriggerListener, true);
        window.removeEventListener('click', nativeMenuTriggerListener, true);
        nativeMenuTriggerListener = null;
      }
      if (nativeMenuKeyListener) {
        window.removeEventListener('keydown', nativeMenuKeyListener, true);
        nativeMenuKeyListener = null;
      }
      if (subObserver) {
        subObserver.disconnect();
        subObserver = null;
        observedSubBody = null;
      }
      if (subFrameLoadTarget && subFrameLoadListener) {
        subFrameLoadTarget.removeEventListener('load', subFrameLoadListener);
        subFrameLoadTarget = null;
        subFrameLoadListener = null;
      }
      if (observer) {
        observer.disconnect();
        observer = null;
      }
      if (outsideMenuListener) {
        document.removeEventListener('click', outsideMenuListener, true);
        outsideMenuListener = null;
      }
      if (rafId) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
      if (timerId) {
        clearTimeout(timerId);
        timerId = 0;
      }
      if (clickRafId) {
        cancelAnimationFrame(clickRafId);
        clickRafId = 0;
      }
      if (clickTimerId) {
        clearTimeout(clickTimerId);
        clickTimerId = 0;
      }
      dirtyNodes.clear();
      closeLanguagePopover();
      if (fullUninstall) {
        document.getElementById('agi18n-language-row')?.remove();
        document.getElementById('agi18n-ai-lang-row')?.remove();
        document.getElementById('agi18n-ide-appearance-sec')?.remove();
        document.getElementById('agi18n-custom-css')?.remove();
        if (document.body) restoreDom(document.body);
      }
    }

    window.__AGI18N_RUNTIME__ = {
      buildId,
      locale,
      enabled,
      dictCount: Object.keys(dict).length,
      textOrigMap,
      untranslated: untrackedSet,
      switchLocale: requestLocaleSwitch,
      isNativeMenuHookArmed: () => menuHookActive,
      armNativeMenuHook,
      disarmNativeMenuHook,
      rescan() {
        if (enabled && document.body) walkAndLocalize(document.body);
        ensureAppearanceLanguageRow();
        return Array.from(untrackedSet);
      },
      collectUntranslated() {
        if (enabled && document.body) walkAndLocalize(document.body);
        return Array.from(untrackedSet).filter(
          (item) => !dict[item] && !customExemptSet.has(item) && isCandidateUiPhrase(item)
        );
      },
      teardown
    };

    if (document.body) mount();
    else window.addEventListener('DOMContentLoaded', mount, { once: true });
  };
})();
