    import { fetchApi, getBackoffFailures } from "/js/api.js";
    import { fmtAge, chipState, chipGlyph } from "/js/ui-utils.js";

    document.addEventListener("alpine:init", () => {
      Alpine.store("genesisDashboard", {
        // Tab state
        activeTab: "overview",
        _tabInitialized: { overview: false, chat: false, internals: false, config: false, files: false, work: false, "follow-ups": false, observations: false, traces: false, autonomy: false, memory: false, knowledge: false, campaigns: false, references: false, calibration: false, backup: false, sessions: false, "zero-drop": false, board: false },
        // ── Calibration tab state ──
        calibrationCells: [],
        calibrationSummary: null,
        calibrationLane: "stated",
        calibrationWindow: "90",
        // ── Campaigns tab state ──
        campaignsList: [],
        campaignsMutating: {},
        campaignDetail: null,
        campaignEdit: null,

        // State
        health: {},
        activity: [],
        sessions: [],

        configFiles: [],
        // providerActivity moved to operationalVitals
        errorSummary: { groups: [], active_alerts: [], totals: { events: 0, dead_letters: 0, deferred_failures: 0 }, partial: false, sources_failed: [] },
        budgets: [],
        // providerHealthSummary removed — provider data now in health.api_keys
        routingConfig: null,
        approvals: [],
        queueReview: {
          clearingIds: {},
          clearingAll: false,
          message: null,
          error: null,
        },
        budgetEditor: {
          budget_type: "daily",
          limit_usd: "",
          warning_pct: "0.8",
          saving: false,
          message: null,
          error: null,
        },
        routingEditor: {
          siteId: null,
          chainText: "",
          default_paid: false,
          never_pays: false,
          saving: false,
          reloading: false,
          message: null,
          error: null,
          reloadMessage: null,
          reloadError: null,
        },
        filters: { subsystem: "", minSeverity: "info" },
        sessionFilters: { status: "", sessionType: "", channel: "" },
        pauseState: { paused: false, reason: null, since: null, toggling: false },
        activityTimeRange: "24h",
        expandedSession: null,
        sessionEvents: [],
        selectedModule: null,
        loading: true,
        lastHealthUpdate: null,
        configExpanded: false,
        configCategoryFilter: null,
        configModal: {
          open: false,
          name: "",
          content: "",
          loadedName: "",
          syntax: "markdown",
          version: null,
          editable: true,
          deletable: false,
          dirty: false,
          saving: false,
          saveMessage: null,
          saveError: null,
          fetch: { state: "idle", lastSuccess: null, error: null },
        },
        surplusModal: {
          open: false,
          data: null,
          filter: null,
          fetch: { state: "idle", lastSuccess: null, error: null },
        },
        ccSessionsModal: {
          open: false,
          data: null,
          filter: null,
          fetch: { state: "idle", lastSuccess: null, error: null },
        },
        sessionsTab: {
          data: null,
          filter: null,
          selectedId: null,
          detail: null,
          detailError: null,
          resolvingId: null,
          fetch: { state: "idle", lastSuccess: null, error: null },
        },
        outreachModal: {
          open: false,
          messages: [],
          pendingApprovals: [],
          categoryFilter: null,
          fetch: { state: "idle", lastSuccess: null, error: null },
        },
        mcpModal: {
          open: false,
          data: null,
          fetch: { state: "idle", lastSuccess: null, error: null },
        },
        egoModal: {
          open: false,
          tab: "overview",
          proposalFilter: null,
          cycles: [],
          proposals: [],
          cadence: null,
          followUps: [],
          vcr: null,
          expandedCycle: null,
          rejectingId: null,
          rejectReason: "",
          resolveError: "",
          fetch: { state: "idle", lastSuccess: null, error: null },
        },
        egoStatus: null,
        apiKeysModal: { open: false },
        modules: [],
        providersDetail: [],
        operationalVitals: null,
        autonomousCliPolicy: null,
        cognitiveState: null,
        essentialKnowledge: null,
        awarenessSignals: null,
        jobHealth: null,
        schedulerData: { subsystems: [], total_jobs: 0 },
        userJobs: { jobs: [] },
        evalMetrics: null,
        subsystemGrades: null,
        benchAB: null,
        autonomyConfig: null,
        approvalActions: {},
        _restartingBridge: false,
        _restartingHF: false,
        error: null,

        // ── Chat terminal state ───────────────────────────────────
        _terminalWindow: null,

        // ── Files tab state ────────────────────────────────────────
        fileBrowser: {
          path: null,
          parent: null,
          entries: [],
          loading: false,
          selectedFile: null,
          fileContent: null,
          fileMode: "text",
          fileWritable: false,
          fileVersion: null,
          fileDirty: false,
          saving: false,
          sidebarCollapsed: false,
          _resizing: false,
        },
        fileUpload: { dragging: false, uploading: false, error: null, success: null, progress: null },

        // ── Work tab state (tasks + sessions + follow-ups) ──────
        taskList: [],
        taskActive: {},
        taskExpanded: null,
        taskDetail: null,
        taskDetailSteps: [],
        taskTimeline: [],
        taskLinkedFollowUps: [],
        tasksView: 'active',       // 'active' or 'completed'
        sessionsList: [],
        sessionsView: 'active',    // 'active' or 'history'
        sessionsExpanded: null,

        // ── Comms state (on Chat tab) ────────────────────────────
        commsOutreach: [],
        commsProposals: [],
        commsInformational: [],
        commsPendingApprovals: [],
        commsCounts: {},
        commsView: 'pending',
        commsTab: 'proposals',
        commsProposalFilter: null,
        commsCategoryFilter: null,
        commsRejectingId: null,
        commsRejectReason: '',
        commsResolveError: '',

        // ── Directives & goals (ego visibility — read + user retire) ──
        // Shared by the Chat-tab strips and the ego-modal Overview card.
        egoDirectives: { active: [], resolved: [] },
        egoGoals: { user: [], genesis_ego: [] },
        retiringDirectiveId: null,

        // ── Memory tab state ──────────────────────────────────────
        memorySearch: { query: "", results: [], loading: false },
        memoryRecent: { items: [], total: 0, loading: false },
        memoryStats: {},
        memoryIntegrity: {},
        memoryDetail: null,
        knowledgeQuery: "",
        knowledgeSearchResults: [],
        knowledgeRecent: [],
        knowledgeStats: null,
        knowledgeDetail: null,
        // Upload state
        knowledgeUpload: {
          dragging: false,
          file: null,
          uploading: false,
          confirm: false,
          uploadId: null,
          projectType: "",
          domain: "",
          purpose: "",
          context: "",
          mode: "extract",
          error: null,
        },
        knowledgeUploads: [],
        knowledgeTaxonomy: { project_types: [], domains: [] },
        _uploadPollInterval: null,
        // Tracked GitHub repositories (recon watchlist)
        watchlistEntries: [],
        watchlistForm: { name: '', repo: '', track: 'releases,commits', priority: 'medium', notes: '' },
        watchlistMsg: null,
        watchlistSaving: false,

        // ── References tab state ──────────────────────────────────
        referenceByKind: {},
        referenceTotal: 0,
        referenceQuery: "",
        referenceSearchResults: [],
        referenceKindFilter: "",
        referenceKinds: [],
        referenceStats: null,
        referenceDetail: null,
        revealedValues: {},
        // A credential's description is held out with its value (#2426):
        // the reveal returns it, and it is shown only while revealed.
        revealedDescriptions: {},
        // One token per reference for its latest reveal request: a response
        // that arrives after a hide (or a newer reveal) is discarded.
        revealTokens: {},
        _revealSeq: 0,
        // The latest detail request: a response that arrives after the detail
        // view closed (or after another reference was opened) is discarded.
        _detailSeq: 0,
        _detailId: null,
        // Why a reveal failed (the server's own message, e.g. a missing value).
        revealErrors: {},

        // ── Confirm modal state ──────────────────────────────────
        confirmModal: { show: false, title: '', message: '', _resolve: null },

        // ── Backup tab state ──────────────────────────────────────
        backupStatus: null,
        backupConfig: null,
        backupConfigForm: {
          repo: '', tier2_backend: 'none', local_path: '',
          nas: '', nas_user: '', nas_pass: '', passphrase: '',
          schedule_interval: '6h', schedule_enabled: true,
        },
        backupConfigSaving: false,
        backupConfigMsg: null,
        // Only POST the schedule (a stateful cron side-effect) when the user
        // actually touches the schedule controls — a plain Save must not
        // silently install/replace the cron job.
        scheduleDirty: false,

        // ── Update state ─────────────────────────────────────────
        updateStatus: null,
        // What this machine runs and holds that origin/main does not
        // (/api/genesis/deployed-state): the full reading, or counts only.
        deployedState: null,
        _deployedStateInterval: null,
        // Each fetch's sequence number, and the newest one applied: a slower,
        // older reply never overwrites a newer reading or error.
        _deployedSeq: 0,
        _deployedApplied: 0,
        updateProgress: null,
        _updating: false,
        _updateReconnecting: false,
        _checkingForUpdates: false,
        _checkUpToDate: false,
        _resolvingConflicts: false,

        // ── Settings hub state ────────────────────────────────────
        settingsDomains: null,
        settingsData: {},         // domain_name → config object
        settingsShown: {},        // domain_name → config as loaded (sent back as __shown on save)
        settingsEditing: null,    // domain being edited
        settingsViewing: null,    // readonly domain being viewed
        systemTimezone: null,     // current tz from /api/genesis/settings/timezone
        timezoneOptions: [],      // IANA zone list for the dropdown (from same GET)
        timezoneSaving: false,    // true while a timezone POST is in flight
        settingsSaving: false,
        settingsRestartMessage: null,

        // ── Auth state ────────────────────────────────────────────
        authEnabled: false,

        // ── Provider Keys state ──────────────────────────────────
        secretsGroups: null,
        secretsEditing: {},       // key_name → true when input open
        secretsSaving: false,
        secretsValues: {},        // key_name → input value during edit
        secretsSeeded: {},        // key_name → the value the buffer OPENED with
        secretsWithheld: false,   // server redacted every value (not logged in)
        // ── First-run onboarding wizard (Setup card on Overview) ──
        setupStatus: null,        // {onboarded,password_set,cc_oauth,llm_key_present,embedding_key_present,floor_met,identity_set}
        setupCardDismissed: false,
        pwNudgeDismissed: false,
        setupStep: 1,             // 1=password 2=key 3=identity 4=done
        setupBusy: false,
        setupMsg: null,           // {type,text}
        setupPassword: "",
        setupProviderIdx: 0,
        setupKeyValue: "",
        setupKeyTest: null,       // 'testing' | {valid,error}
        setupIdentity: "",
        setupIdentityLoaded: false,
        setupProviders: [
          // Tagged by which floor leg (onboarding/floor.py) the key satisfies: every
          // "chat" type must be one the floor counts, which
          // tests/test_dashboard/test_setup_providers_js.py checks. "optional" keys
          // satisfy no leg: NVIDIA NIM is in no shipped chain, so the floor
          // does not count it. Not offered here:
          // Anthropic (no type:anthropic provider — Claude routes via OpenRouter),
          // Voyage (rerank-only, not embedding), and DeepSeek, whose key does count
          // for the chat leg.
          {label: "OpenRouter (chat)",       keyName: "API_KEY_OPENROUTER", providerType: "openrouter", kind: "chat",      testable: true},
          {label: "Groq (chat)",             keyName: "API_KEY_GROQ",       providerType: "groq",       kind: "chat",      testable: true},
          {label: "Mistral (chat)",          keyName: "API_KEY_MISTRAL",    providerType: "mistral",    kind: "chat",      testable: true},
          {label: "DeepInfra (embeddings)",  keyName: "API_KEY_DEEPINFRA",  providerType: "deepinfra",  kind: "embedding", testable: false},
          {label: "Qwen / DashScope (embeddings)", keyName: "API_KEY_QWEN", providerType: "qwen", kind: "embedding", testable: false},
          {label: "NVIDIA NIM (optional; not used by default — add it to a job's chain to use it)", keyName: "API_KEY_NVIDIA_NIM", providerType: "nvidia_nim", kind: "optional", testable: false},
        ],
        secretsMessage: null,     // {type, text}

        // ── Readiness panel (persistent, Overview) — renders setupStatus; no new fetch ──
        readinessPanelOpen: true,    // in-memory; smart-defaulted in loadSetupStatus (auto-collapsed at T3)
        readinessPanelTouched: false, // set once the user toggles, so the smart default stops overriding
        setupStatusStale: false,     // last refresh failed → the shown snapshot may be out of date
        // A reactive wall clock for retained-state ages: Date.now() in a template
        // is not reactive, so a banner or an age that reads it freezes at first
        // render. Ticks every 30 s and on returning to the page (init).
        now: Date.now(),

        fetchState: {
          health: { state: "idle", lastSuccess: null, error: null },
          activity: { state: "idle", lastSuccess: null, error: null },
          sessions: { state: "idle", lastSuccess: null, error: null },

          // providerActivity removed — data now in operationalVitals
          attention: { state: "idle", lastSuccess: null, error: null },
          budgets: { state: "idle", lastSuccess: null, error: null },
          routing: { state: "idle", lastSuccess: null, error: null },
          approvals: { state: "idle", lastSuccess: null, error: null },
          modules: { state: "idle", lastSuccess: null, error: null },
          providersDetail: { state: "idle", lastSuccess: null, error: null },
          cognitive: { state: "idle", lastSuccess: null, error: null },
          awarenessSignals: { state: "idle", lastSuccess: null, error: null },
          jobHealth: { state: "idle", lastSuccess: null, error: null },
          autonomyConfig: { state: "idle", lastSuccess: null, error: null },
          autonomousCliPolicy: { state: "idle", lastSuccess: null, error: null },
          // Tab-list panels: gate "No X found" empty states on first load
          // (state === "loading") so a slow fetch doesn't flash a lie.
          observations: { state: "idle", lastSuccess: null, error: null },
          tasks: { state: "idle", lastSuccess: null, error: null },
          workSessions: { state: "idle", lastSuccess: null, error: null },
          cockpit: { state: "idle", lastSuccess: null, error: null },
          comms: { state: "idle", lastSuccess: null, error: null },
          autonomyGrants: { state: "idle", lastSuccess: null, error: null },
          autonomySends: { state: "idle", lastSuccess: null, error: null },
          campaigns: { state: "idle", lastSuccess: null, error: null },
          watchlist: { state: "idle", lastSuccess: null, error: null },
          knowledgeRecent: { state: "idle", lastSuccess: null, error: null },
          zeroDrop: { state: "idle", lastSuccess: null, error: null },
          board: { state: "idle", lastSuccess: null, error: null },
        },

        // Polling interval IDs
        _healthInterval: null,
        _backupInterval: null,
        _activityInterval: null,

        _sessionsInterval: null,
        _ccSessionsTabInterval: null,
        _modulesInterval: null,
        _routingInterval: null,
        _approvalsInterval: null,
        _cognitiveInterval: null,
        _ekInterval: null,
        _awarenessInterval: null,
        _jobHealthInterval: null,
        _tasksInterval: null,
        _workSessionsInterval: null,
        _observationsInterval: null,
        _zeroDropInterval: null,
        // Monotonic request token — see fetchZeroDrop. Declared here rather
        // than created on first use so it is visible as state.
        _zeroDropFetchToken: 0,
        // The token of the last request that actually INSTALLED a board. A
        // failure is discardable only against this one, never against the
        // started-token above — see `_newerRequestSucceeded`. Declared beside
        // its sibling for the same reason, and because a key created on first
        // use is invisible to the member scan in test_webui_js_integrity.
        _zeroDropSucceededToken: 0,
        // The Board tab's own pair, for the same out-of-order reason (see
        // fetchBoard). Separate tokens: two tabs never share request order.
        _boardInterval: null,
        _boardFetchToken: 0,
        _boardSucceededToken: 0,
        _cockpitInterval: null,
        _commsInterval: null,
        _tracesInterval: null,

        // Zero-drop accounting view — the whole five-part dict from one
        // endpoint. `null` means NOT FETCHED, which the panel must render
        // differently from a fetched-and-empty board.
        zeroDropView: null,
        // Board tab: board_status's own output. `null` means NOT FETCHED.
        boardView: null,

        // Observations tab state
        observationsList: [],
        observationsHasMore: false,
        observationsExpanded: null,
        observationsView: 'unresolved',
        observationsFilters: { priority: '', type: '', source: '' },
        observationsAvailableFilters: { types: [], sources: [] },
        observationsCounts: { counts: {}, total_unsurfaced: 0, total_unresolved: 0 },
        observationsResolving: {},
        observationsMarkingRead: {},
        observationsBatchIds: {},

        // Follow-ups cockpit tab state
        cockpitList: [],
        cockpitTotal: 0,
        cockpitPage: 1,
        cockpitPageSize: 50,
        cockpitFilters: { kind: 'follow_up', domain: '', status: '', source: '', search: '' },
        cockpitSort: 'priority',
        cockpitHideDone: true,   // default: hide completed/failed (actionable view)
        cockpitAvailableFilters: { sources: [], statuses: [] },
        cockpitExpanded: null,
        cockpitBatchIds: {},
        cockpitMutating: {},

        // Traces tab state
        tracesList: [],
        tracesExpanded: null,
        tracesWaterfall: { rows: [], traceStart: 0, traceTotal: 0 },
        tracesSpanExpanded: null,
        tracesLoadingTrace: false,
        _traceReq: 0,

        // Autonomy tab state
        autonomyGrants: [],
        autonomySends: [],
        autonomyLoading: false,
        autonomyFlagging: {},
        _autonomyInterval: null,

        // Tab management
        _TAB_INTERVALS: {
          overview:  ["_cognitiveInterval", "_ekInterval", "_modulesInterval", "_deployedStateInterval"],
          chat:      ["_commsInterval", "_approvalsInterval"],
          internals: ["_awarenessInterval", "_routingInterval", "_jobHealthInterval", "_activityInterval", "_sessionsInterval"],
          config:    [],
          files:     [],
          work:      ["_tasksInterval", "_workSessionsInterval"],
          observations: ["_observationsInterval"],
          "follow-ups": ["_cockpitInterval"],
          traces:    ["_tracesInterval"],
          autonomy:  ["_autonomyInterval"],
          memory:    [],
          knowledge: [],
          campaigns: ["_campaignsInterval"],
          backup:    ["_deployedStateInterval"],
          sessions:  ["_ccSessionsTabInterval"],
          "zero-drop": ["_zeroDropInterval"],
          board:     ["_boardInterval"],
        },

        // ── Campaigns ──
        async fetchCampaigns() {
          this.startFetch("campaigns");
          try {
            const resp = await fetchApi("/api/genesis/campaigns/list");
            if (resp && resp.ok) {
              const data = await resp.json();
              this.campaignsList = data.campaigns || [];
              if (data.timezone) {
                this.systemTimezone = data.timezone;
              }
              this.finishFetch("campaigns");
            } else {
              this.failFetch("campaigns", "Campaigns endpoint returned an error");
            }
          } catch (e) {
            console.warn("fetchCampaigns failed:", e);
            this.failFetch("campaigns", "Failed to fetch campaigns");
          }
        },
        formatCampaignTime(iso) {
          if (!iso) return "—";
          const d = new Date(iso);
          if (Number.isNaN(d.getTime())) return String(iso);
          const tz = this.systemTimezone;
          try {
            return tz ? d.toLocaleString(undefined, { timeZone: tz }) : d.toLocaleString();
          } catch {
            return d.toLocaleString();
          }
        },
        async openCampaignDetail(name) {
          try {
            const resp = await fetchApi(`/api/genesis/campaigns/${encodeURIComponent(name)}/detail`);
            if (resp && resp.ok) { this.campaignDetail = await resp.json(); }
          } catch (e) { console.warn("campaign detail failed:", e); }
        },
        closeCampaignDetail() { this.campaignDetail = null; },
        async _campaignMutate(name, path, body) {
          this.campaignsMutating = { ...this.campaignsMutating, [name]: true };
          try {
            const resp = await fetchApi(`/api/genesis/campaigns/${encodeURIComponent(name)}${path}`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body || {}),
            });
            const data = await resp.json().catch(() => ({}));
            if (resp && resp.ok) {
              await this.fetchCampaigns();
              if (this.campaignDetail && this.campaignDetail.name === name) {
                await this.openCampaignDetail(name);
              }
              return true;
            }
            alert("Campaign action failed: " + (data.error || resp.status));
          } catch (e) {
            console.warn("campaign mutate failed:", e);
            alert("Campaign action failed: " + e);
          } finally {
            const m = { ...this.campaignsMutating }; delete m[name]; this.campaignsMutating = m;
          }
          return false;
        },
        pauseCampaign(name) { return this._campaignMutate(name, "/pause", {}); },
        resumeCampaign(name) { return this._campaignMutate(name, "/resume", {}); },
        triggerCampaign(name) {
          if (!confirm(`Trigger '${name}' now? This dispatches a session and may incur cost.`)) return;
          return this._campaignMutate(name, "/trigger", {});
        },
        startCampaignEdit(c) {
          this.campaignEdit = {
            name: c.name,
            cron_cadence: c.cadence || "",
            model: c.model || "sonnet",
            effort: c.effort || "medium",
            max_daily_cost_usd: c.max_daily_cost_usd ?? 1.0,
            jitter_seconds: c.jitter_seconds ?? 0,
          };
        },
        cancelCampaignEdit() { this.campaignEdit = null; },
        async saveCampaignEdit() {
          const e = this.campaignEdit; if (!e) return;
          const ok = await this._campaignMutate(e.name, "/update", {
            cron_cadence: e.cron_cadence,
            model: e.model,
            effort: e.effort,
            max_daily_cost_usd: e.max_daily_cost_usd,
            jitter_seconds: e.jitter_seconds,
          });
          if (ok) this.campaignEdit = null;
        },

        initTab() {
          const hash = location.hash.replace("#", "") || "overview";
          const valid = ["overview", "chat", "internals", "config", "files", "work", "follow-ups", "observations", "traces", "autonomy", "memory", "knowledge", "campaigns", "references", "calibration", "backup", "sessions", "zero-drop", "board"];
          this.activeTab = valid.includes(hash) ? hash : "overview";
          window.addEventListener("hashchange", () => {
            const h = location.hash.replace("#", "");
            if (valid.includes(h) && h !== this.activeTab) {
              this._onTabChange(this.activeTab, h);
              this.activeTab = h;
            }
          });
        },

        _onTabChange(oldTab, newTab) {
          this._stopTabIntervals(oldTab);
          this._startTabIntervals(newTab);
          // Class-fix for stale setup-status: any mutation elsewhere (Provider Keys,
          // ego/Settings, the wizard) that changes the readiness signals is reflected
          // when the user returns to Overview — no full page reload, no per-path patching.
          if (newTab === "overview") { this.loadSetupStatus(); }
        },

        _stopTabIntervals(tab) {
          for (const key of (this._TAB_INTERVALS[tab] || [])) {
            if (this[key]) { clearInterval(this[key]); this[key] = null; }
          }
        },

        _startTabIntervals(tab) {
          const first = !this._tabInitialized[tab];
          this._tabInitialized[tab] = true;
          switch (tab) {
            case "overview":
              if (first) { this.fetchCognitive(); this.fetchEssentialKnowledge(); this.fetchModules(); this.fetchProvidersDetail(); }
              this._cognitiveInterval = setInterval(() => this.fetchCognitive(), 60000);
              this._ekInterval = setInterval(() => this.fetchEssentialKnowledge(), 120000);
              this._modulesInterval = setInterval(() => { this.fetchModules(); this.fetchProvidersDetail(); }, 30000);
              // Every activation reads again: the interval stopped while away.
              this.fetchDeployedState();
              // The route keeps a reading 30 s; a minute is often enough for one line.
              this._deployedStateInterval = setInterval(() => this.fetchDeployedState(), 60000);
              break;
            case "internals":
              if (first) { this.fetchAwarenessSignals(); this.fetchOperationalVitals(); this.fetchAutonomyConfig(); this.fetchAutonomousCliPolicy(); this.fetchRoutingConfig(); this.fetchJobHealth(); this.fetchSchedulerData(); this.fetchEvalMetrics(); this.fetchApprovals(); this.fetchActivity(); this.fetchSessions(); }
              this._awarenessInterval = setInterval(() => this.fetchAwarenessSignals(), 30000);
              this._routingInterval = setInterval(() => this.fetchRoutingConfig(), 15000);
              this._jobHealthInterval = setInterval(() => { this.fetchJobHealth(); this.fetchSchedulerData(); }, 60000);
              this._activityInterval = setInterval(() => this.fetchActivity(), 10000);
              this._sessionsInterval = setInterval(() => this.fetchSessions(), 30000);
              break;
            case "config":
              if (first) { this.fetchConfigFiles(); this.fetchBudgets(); this.fetchSettingsDomains(); this.fetchAutonomousCliPolicy(); }
              // Secrets refresh on EVERY activation, not just the first. The
              // panel renders a disclosure decision, and that decision can
              // change while the operator is on another tab — setting a
              // password through the Overview wizard is the ordinary way it
              // happens. Fetching only once left the editor believing values
              // were still withheld, blocking reveal and clear until a full
              // page reload. Same reasoning the Chat tab already applies to
              // directives and goals.
              this.fetchSecrets();
              break;
            case "chat":
              // Re-fit terminal on tab re-entry
              if (!first && this._xterm && this._fitAddon) { this._fitAddon.fit(); }
              if (first) { this.fetchComms(); this.fetchApprovals(); }
              // Refresh directives/goals on every Chat activation (not just first)
              // so re-entry can't show standing state that changed elsewhere while
              // the dashboard stayed open. Rarely changes → refreshed here, not polled.
              this.fetchEgoDirectivesGoals();
              this._commsInterval = setInterval(() => this.fetchComms(), 15000);
              this._approvalsInterval = setInterval(() => this.fetchApprovals(), 15000);
              break;
            case "files":
              if (first) { this.fetchFiles(); }
              break;
            case "work":
              if (first) { this.fetchTasks(); this.fetchWorkSessions(); }
              this._tasksInterval = setInterval(() => this.fetchTasks(), 5000);
              this._workSessionsInterval = setInterval(() => this.fetchWorkSessions(), 10000);
              break;
            case "observations":
              if (first) { this.fetchObservations(); this.fetchObservationsFilters(); }
              // Summary refresh lives on the global 15s poll (badge is chrome).
              this._observationsInterval = setInterval(() => this.fetchObservations(), 30000);
              break;
            case "follow-ups":
              if (first) { this.fetchCockpit(); this.fetchCockpitFilters(); }
              this._cockpitInterval = setInterval(() => this.fetchCockpit(), 30000);
              break;
            case "zero-drop":
              // Fetches on EVERY entry, deliberately diverging from the
              // `if (first)` its siblings use — do not "fix" this back to match
              // them. `first` is false forever after the first visit, so on
              // re-entry a sibling tab renders its retained payload until the
              // next interval tick. For those tabs that is unremarkable. This
              // one asserts that a number is current, and its stale banner is
              // driven by FETCH state — so a re-entry that attempts no fetch
              // leaves the state healthy and the banner silent while the board
              // shows a figure up to a minute old. A board claiming a
              // trustworthy zero cannot apply a weaker standard to itself than
              // it applies to its sources. One extra request per tab click is
              // the whole cost.
              this.fetchZeroDrop();
              this._zeroDropInterval = setInterval(() => this.fetchZeroDrop(), 60000);
              break;
            case "board":
              // Every entry, like zero-drop: the tab states how old its numbers
              // are, so a re-entry must not show a retained summary as current.
              this.fetchBoard();
              this._boardInterval = setInterval(() => this.fetchBoard(), 60000);
              break;
            case "traces":
              if (first) { this.fetchSpansRecent(); }
              this._tracesInterval = setInterval(() => this.fetchSpansRecent(), 30000);
              break;
            case "autonomy":
              if (first) { this.refreshAutonomy(); }
              this._autonomyInterval = setInterval(() => { this.fetchAutonomyGrants(); this.fetchAutonomySends(); }, 30000);
              break;
            case "memory":
              if (first) { this.fetchMemoryRecent(); this.fetchMemoryStats(); this.fetchMemoryIntegrity(); }
              break;
            case "knowledge":
              if (first) { this.fetchKnowledgeRecent(); this.fetchKnowledgeStats(); this.fetchKnowledgeUploads(); this.fetchKnowledgeTaxonomy(); this.fetchWatchlist(); }
              // Resume polling if any uploads are processing
              if (this.knowledgeUploads.some(u => u.status === "processing")) { this._startUploadPolling(); }
              break;
            case "campaigns":
              if (first) { this.fetchCampaigns(); }
              this._campaignsInterval = setInterval(() => this.fetchCampaigns(), 30000);
              break;
            case "references":
              if (first) { this.fetchReferenceList(); this.fetchReferenceStats(); }
              break;
            case "calibration":
              if (first) { this.fetchCalibration(); }
              break;
            case "backup":
              if (first) { this.fetchBackupStatus(); this.fetchBackupConfig(); this.fetchUpdateStatus(); this.fetchUpdateProgress(); }
              this.fetchDeployedState();
              // Kept fresh while the tab is open: an update or a deploy changes it.
              this._deployedStateInterval = setInterval(() => this.fetchDeployedState(), 60000);
              break;
            case "sessions":
              if (first) { this.fetchSessionsTab(); }
              this._ccSessionsTabInterval = setInterval(() => {
                this.fetchSessionsTab();
                if (this.sessionsTab.selectedId) this.fetchSessionCharter(this.sessionsTab.selectedId, { silent: true });
              }, 15000);
              break;
          }
        },

        navigateTo(tab, anchor) {
          if (this.activeTab !== tab) {
            location.hash = tab;
            if (anchor) {
              setTimeout(() => {
                const el = document.getElementById(anchor);
                if (el) el.scrollIntoView({ behavior: "smooth" });
              }, 50);
            }
          } else if (anchor) {
            const el = document.getElementById(anchor);
            if (el) el.scrollIntoView({ behavior: "smooth" });
          }
        },

        // Lifecycle
        async onOpen() {
          // Check auth status (non-blocking, best-effort)
          this.checkAuth();

          // Always fetch: health, errors, pause, update status, approvals,
          // observations summary (badge is chrome — needed on all tabs)
          await Promise.all([
            this.fetchHealth(),
            this.fetchErrorSummary(),
            this.fetchPauseState(),
            this.fetchUpdateStatus(),
            this.fetchEgoStatus(),
            this.fetchApprovals(),
            this.fetchObservationsSummary(),
            this.loadSetupStatus(),
          ]);

          // Initialize tab from URL hash and fetch tab-specific data
          this.initTab();
          this._startTabIntervals(this.activeTab);

          this.loading = false;

          // Always-on polling: health snapshot drives the attention strip on all tabs.
          // Uses probabilistic skip when server is failing to reduce load during
          // recovery (exponential backoff is in api.js; this reduces poll frequency).
          this._healthInterval = setInterval(() => {
            const failures = typeof getBackoffFailures === "function" ? getBackoffFailures() : 0;
            if (failures > 0) {
              const skipProb = 1 - (1 / Math.pow(2, Math.min(failures, 6)));
              if (Math.random() < skipProb) return;
            }
            this.fetchHealth();
            this.fetchErrorSummary();
            this.fetchPauseState();
            this.fetchEgoStatus();
            this.fetchObservationsSummary();
          }, 15000);

          // The clock retained-state ages read (`now`, `retainedAge`). It ticks
          // whatever the fetches do, because the banners it feeds describe the
          // very outage in which no fetch succeeds.
          this._clockInterval = setInterval(() => { this.now = Date.now(); }, 30000);
          document.addEventListener("visibilitychange", () => {
            if (!document.hidden) this.now = Date.now();
          });

          // Fire-and-forget: drives the page-top backup banner on every tab. Must
          // NOT gate initial paint — /backup/status shells out to git + systemctl,
          // and backupBanner() is null-safe until backupStatus resolves (the banner
          // just appears once it does). The banner reads the server-computed
          // backup_health only — it does NOT depend on backupConfig, so there is no
          // status/config fetch race and no need to fetch the config here.
          this.fetchBackupStatus();
          // Backup state changes slowly (6h cadence) and the route shells out to
          // systemctl, so poll on a slow, separate cadence — catches an unattended
          // scheduled-backup failure without a reload, at negligible cost.
          this._backupInterval = setInterval(() => this.fetchBackupStatus(), 180000);
        },

        cleanup() {
          if (this._healthInterval) clearInterval(this._healthInterval);
          if (this._backupInterval) clearInterval(this._backupInterval);
          if (this._clockInterval) clearInterval(this._clockInterval);
          // Every tab in the registry, not a hand-kept list beside it. The
          // literal here named eight of the sixteen, so half the panels — this
          // one included — kept polling through cleanup. It costs nothing on
          // `beforeunload`, where the page is being torn down anyway, but the
          // list is a second place to remember a tab and this panel is the
          // proof it gets forgotten.
          for (const tab of Object.keys(this._TAB_INTERVALS)) {
            this._stopTabIntervals(tab);
          }
          // Terminal runs in its own window — no cleanup needed here
        },

        // Fetch methods
        async fetchHealth() {
          this.startFetch("health");
          try {
            const resp = await fetchApi("/api/genesis/health");
            if (resp && resp.ok) {
              this.health = await resp.json();
              this.lastHealthUpdate = Date.now();
              this.error = null;
              this.finishFetch("health");
            } else {
              this.failFetch("health", "Health endpoint returned an error");
            }
          } catch (e) {
            console.warn("Health fetch failed:", e);
            this.error = "Failed to fetch health data";
            this.failFetch("health", "Failed to fetch health data");
          }
        },

        get healthStale() {
          if (!this.lastHealthUpdate) return false;
          return (Date.now() - this.lastHealthUpdate) > 60000;
        },

        // fetchProviderHealth() removed — provider data now in health.api_keys

        async fetchActivity() {
          this.startFetch("activity");
          try {
            let url = "/api/genesis/activity?limit=100";
            if (this.filters.minSeverity) url += `&min_severity=${this.filters.minSeverity}`;
            if (this.filters.subsystem) url += `&subsystem=${this.filters.subsystem}`;
            // Time range filter
            const ranges = { "1h": 1, "6h": 6, "24h": 24, "7d": 168 };
            const hours = ranges[this.activityTimeRange] || 1;
            const since = new Date(Date.now() - hours * 3600000).toISOString();
            url += `&since=${since}`;
            const resp = await fetchApi(url);
            if (resp && resp.ok) {
              this.activity = await resp.json();
              this.finishFetch("activity");
            } else {
              this.failFetch("activity", "Activity feed unavailable");
            }
          } catch (e) {
            console.warn("Activity fetch failed:", e);
            this.failFetch("activity", "Activity feed unavailable");
          }
        },

        async fetchSessions() {
          this.startFetch("sessions");
          try {
            let url = "/api/genesis/sessions?limit=50";
            if (this.sessionFilters.status) url += `&status=${this.sessionFilters.status}`;
            if (this.sessionFilters.sessionType) url += `&session_type=${this.sessionFilters.sessionType}`;
            if (this.sessionFilters.channel) url += `&channel=${this.sessionFilters.channel}`;
            const resp = await fetchApi(url);
            if (resp && resp.ok) {
              this.sessions = await resp.json();
              this.finishFetch("sessions");
            } else {
              this.failFetch("sessions", "Session history unavailable");
            }
          } catch (e) {
            console.warn("Sessions fetch failed:", e);
            this.failFetch("sessions", "Session history unavailable");
          }
        },

        async toggleSession(sessionId) {
          if (this.expandedSession === sessionId) {
            this.expandedSession = null;
            this.sessionEvents = [];
            return;
          }
          this.expandedSession = sessionId;
          try {
            const resp = await fetchApi(`/api/genesis/sessions/${sessionId}/events`);
            if (resp && resp.ok) this.sessionEvents = await resp.json();
          } catch (e) { this.sessionEvents = []; }
        },


        async fetchConfigFiles() {
          try {
            const resp = await fetchApi("/api/genesis/config-files");
            if (resp && resp.ok) this.configFiles = await resp.json();
          } catch (e) { console.warn("Config files fetch failed:", e); }
        },

        async fetchModules() {
          this.startFetch("modules");
          try {
            const resp = await fetchApi("/api/genesis/modules");
            if (resp && resp.ok) {
              this.modules = await resp.json();
              this.finishFetch("modules");
            } else {
              this.failFetch("modules", "Modules endpoint unavailable");
            }
          } catch (e) {
            console.error("Modules fetch failed:", e);
            this.failFetch("modules", "Modules endpoint unavailable");
          }
        },

        async fetchProvidersDetail() {
          this.startFetch("providersDetail");
          try {
            const resp = await fetchApi("/api/genesis/providers-detail");
            if (resp && resp.ok) {
              this.providersDetail = await resp.json();
              this.finishFetch("providersDetail");
            } else {
              this.failFetch("providersDetail", "Providers endpoint unavailable");
            }
          } catch (e) {
            console.error("Providers detail fetch failed:", e);
            this.failFetch("providersDetail", "Providers endpoint unavailable");
          }
        },

        async fetchOperationalVitals() {
          try {
            const resp = await fetchApi("/api/genesis/operational-vitals");
            if (resp?.ok) this.operationalVitals = await resp.json();
          } catch (e) {
            console.warn("Operational vitals fetch failed:", e);
          }
        },

        async fetchErrorSummary() {
          this.startFetch("attention");
          try {
            const resp = await fetchApi("/api/genesis/unified-errors?grouped=true&limit=6");
            if (resp && resp.ok) {
              this.errorSummary = await resp.json();
              this.finishFetch("attention");
            } else {
              this.failFetch("attention", "Error summary unavailable");
            }
          } catch (e) {
            console.warn("Unified errors fetch failed:", e);
            this.failFetch("attention", "Error summary unavailable");
          }
        },

        async fetchBudgets() {
          this.startFetch("budgets");
          try {
            const resp = await fetchApi("/api/genesis/budgets");
            if (resp && resp.ok) {
              this.budgets = await resp.json();
              this.syncBudgetEditor();
              this.finishFetch("budgets");
            } else {
              this.failFetch("budgets", "Budget config unavailable");
            }
          } catch (e) {
            console.warn("Budget fetch failed:", e);
            this.failFetch("budgets", "Budget config unavailable");
          }
        },

        // ── Chat terminal (opens in new window) ─────────────────
        openTerminal() {
          if (this._terminalWindow && !this._terminalWindow.closed) {
            this._terminalWindow.focus();
            return;
          }
          this._terminalWindow = window.open("/genesis/terminal", "genesis-terminal");
        },

        // ── Files tab fetches ─────────────────────────────────────
        async fetchFiles(path) {
          this.fileBrowser.loading = true;
          try {
            const url = path ? `/api/genesis/files?path=${encodeURIComponent(path)}` : "/api/genesis/files";
            const resp = await fetchApi(url);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.fileBrowser.path = data.path;
              this.fileBrowser.parent = data.parent;
              this.fileBrowser.entries = data.entries;
              this._fileSelSeq = (this._fileSelSeq || 0) + 1;
              this.fileBrowser.selectedFile = null;
              this.fileBrowser.fileContent = null;
            }
          } catch (e) { console.warn("Files fetch failed:", e); }
          this.fileBrowser.loading = false;
        },
        async openFile(filePath) {
          // A later open supersedes this one's response. A successful open starts a
          // new selection generation, so a save sent before it never lands in it,
          // even for the same path; a failed open leaves the selection (and its
          // pending save) alone.
          const seq = this._fileOpenSeq = (this._fileOpenSeq || 0) + 1;
          try {
            const resp = await fetchApi(`/api/genesis/files/read?path=${encodeURIComponent(filePath)}`);
            if (seq !== this._fileOpenSeq) return;
            if (resp && resp.ok) {
              const data = await resp.json();
              if (seq !== this._fileOpenSeq) return;
              this._fileSelSeq = (this._fileSelSeq || 0) + 1;
              this.fileBrowser.selectedFile = data.path;
              this.fileBrowser.fileContent = data.content;
              this.fileBrowser.fileMode = data.mode;
              this.fileBrowser.fileWritable = data.writable;
              // CONVERSATION/STEERING arrive layered, with a version a save sends back.
              this.fileBrowser.fileVersion = data.version || null;
              this.fileBrowser.fileDirty = false;
            }
          } catch (e) { console.warn("File read failed:", e); }
        },
        async saveFile() {
          if (!this.fileBrowser.selectedFile) return;
          this.fileBrowser.saving = true;
          const sent = this.fileBrowser.fileContent;
          // A response for a file that is no longer open (or was reopened since)
          // must not touch the one that is.
          const savedPath = this.fileBrowser.selectedFile;
          const seq = this._fileSelSeq;
          try {
            const resp = await fetchApi("/api/genesis/files/write", {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                path: savedPath,
                content: sent,
                version: this.fileBrowser.fileVersion,
              }),
            });
            if (resp && resp.ok) {
              const saved = await resp.json().catch(() => ({}));
              if (seq !== this._fileSelSeq) {
                if (saved.warning) alert(saved.warning);
                return;
              }
              if (saved.version) this.fileBrowser.fileVersion = saved.version;
              // A layered file comes back as it now resolves (a `---` may be added),
              // unless the user kept typing while the save was in flight.
              if (this.fileBrowser.fileContent === sent) {
                this.fileBrowser.fileDirty = false;
                if (typeof saved.content === "string") this.fileBrowser.fileContent = saved.content;
              }
              if (saved.warning) alert(saved.warning);
            }
            else { const d = await resp.json(); alert(d.error || "Save failed"); }
          } catch (e) { alert("Save failed: " + e.message); }
          finally { this.fileBrowser.saving = false; }
        },
        // Recursively walk dropped directory entries (File and Directory
        // Entries API) into a flat list of { file, relpath }. Folders dropped
        // onto the zone arrive as FileSystemEntry objects, not plain Files —
        // without this they'd be appended to FormData as unreadable dirs and
        // the request would hang. The entries themselves stay valid across
        // awaits; only the parent DataTransferItemList does not, so callers
        // must capture entries synchronously before the first await.
        async _collectDroppedFiles(entries) {
          const out = [];
          const walk = async (entry) => {
            if (entry.isFile) {
              const file = await new Promise((res, rej) => entry.file(res, rej));
              out.push({ file, relpath: entry.fullPath.replace(/^\/+/, "") });
            } else if (entry.isDirectory) {
              const reader = entry.createReader();
              // readEntries returns at most ~100 children per call; loop until
              // it yields an empty batch.
              while (true) {
                const batch = await new Promise((res, rej) => reader.readEntries(res, rej));
                if (!batch.length) break;
                for (const child of batch) await walk(child);
              }
            }
          };
          for (const e of entries) await walk(e);
          return out;
        },
        async uploadFile(event) {
          event.preventDefault();
          this.fileUpload.dragging = false;
          // Re-entrancy guard: ignore new drops/selections while a batch is in
          // flight, so concurrent runs don't interleave the shared uploading/
          // progress flags and misreport UI state.
          if (this.fileUpload.uploading) return;
          this.fileUpload.error = null;
          this.fileUpload.success = null;

          // Capture directory entries SYNCHRONOUSLY — the DataTransferItemList
          // is invalidated once this handler yields to an await.
          let dirEntries = null;
          const dt = event.dataTransfer;
          if (dt && dt.items && dt.items.length && typeof dt.items[0].webkitGetAsEntry === "function") {
            dirEntries = Array.from(dt.items, (it) => it.webkitGetAsEntry()).filter(Boolean);
          }

          this.fileUpload.uploading = true;
          // Build the work list of { file, relpath }. If an actual folder was
          // dropped, walk all entries (files + folders) preserving structure;
          // otherwise use the flat file list (drop or click-to-browse).
          const droppedFolder = !!(dirEntries && dirEntries.some((e) => e && e.isDirectory));
          let items = [];
          try {
            if (droppedFolder) {
              this.fileUpload.progress = "Reading folder…";
              items = await this._collectDroppedFiles(dirEntries);
            } else {
              const flat = Array.from(dt?.files || event.target?.files || []);
              items = flat.map((f) => ({ file: f, relpath: f.name }));
            }
          } catch (e) {
            this.fileUpload.error = `Could not read dropped items: ${e.message}`;
            this.fileUpload.progress = null;
            this.fileUpload.uploading = false;
            return;
          }
          if (items.length === 0) {
            this.fileUpload.progress = null;
            this.fileUpload.uploading = false;
            if (droppedFolder) this.fileUpload.error = "No files found in the dropped folder.";
            if (event.target && event.target.value !== undefined) { event.target.value = ""; }
            return;
          }

          const uploaded = [];
          const failures = [];
          let lastDir = null;
          // Uploads root (…/uploads), derived from the first success by stripping
          // the returned relative path — used as the destination shown for
          // folder / multi-file uploads instead of one file's deep subfolder.
          let uploadRoot = null;
          // Upload each file sequentially via the single-file endpoint so every
          // file gets the backend's sanitize / dedup / size-cap checks. The
          // file's relative path (relpath) lets the backend recreate folder
          // structure under the uploads root.
          for (let i = 0; i < items.length; i++) {
            const { file: f, relpath } = items[i];
            this.fileUpload.progress = items.length > 1
              ? `Uploading ${i + 1} of ${items.length}: ${relpath}`
              : `Uploading ${relpath}...`;
            try {
              const form = new FormData();
              form.append("file", f);
              form.append("relpath", relpath);
              const resp = await fetchApi("/api/genesis/files/upload", { method: "POST", body: form });
              if (resp && resp.ok) {
                const data = await resp.json();
                // Only count a real string relpath: keeps uploaded.length honest for
                // the success message AND guarantees uploaded.every(...) below never
                // dereferences a non-string (defense-in-depth, matching the uploadRoot
                // typeof guard on the next line — the backend always returns a string).
                if (typeof data.filename === "string") uploaded.push(data.filename);
                lastDir = data.path.substring(0, data.path.lastIndexOf("/"));
                if (uploadRoot === null && typeof data.filename === "string") {
                  uploadRoot = data.path.slice(0, data.path.length - data.filename.length).replace(/\/$/, "");
                }
              } else {
                const err = resp ? await resp.json() : {};
                failures.push(`${relpath}: ${err.error || "failed"}`);
              }
            } catch (e) {
              failures.push(`${relpath}: ${e.message}`);
            }
          }
          this.fileUpload.progress = null;
          this.fileUpload.uploading = false;
          if (uploaded.length) {
            // Single file → its own directory; multi/folder → the uploads root.
            const dest = (uploaded.length === 1 ? lastDir : uploadRoot) || "~/.genesis/uploads";
            this.fileUpload.success = uploaded.length === 1
              ? `Uploaded ${uploaded[0]} → ${dest}`
              : `Uploaded ${uploaded.length} files → ${dest} (${uploaded.join(", ")})`;
            // Navigate the browser to WHERE the upload landed (was: stay put). For a
            // folder upload, jump INTO the new top-level folder (uploadRoot/<name>),
            // not its parent; a single loose file → its own directory; multiple loose
            // files → the uploads root. Fall back to refreshing the current dir.
            let navTarget;
            if (droppedFolder) {
              // Derive the folder from the SERVER-sanitized relpath (uploaded[] hold
              // data.filename), NOT the raw client path: the backend rewrites unsafe
              // chars (e.g. "Q3 (final)" → "Q3 _final_"), so navigating to the raw name
              // would 404 and silently no-op — the very "can't see where it went" bug.
              // Enter the top-level folder only when EVERY successful upload shares it
              // (a single-folder drop). A multi-root drop — several folders, or a folder
              // plus loose files — has no single destination, so land on the uploads
              // root rather than hiding the rest of the upload inside one folder.
              const seg = (uploaded[0] || "").split("/")[0];
              const allShare = !!seg && uploaded.every((p) => p.includes("/") && p.split("/")[0] === seg);
              navTarget = allShare ? `${uploadRoot}/${seg}` : uploadRoot;
            } else {
              navTarget = uploaded.length === 1 ? lastDir : uploadRoot;
            }
            if (navTarget) { this.fetchFiles(navTarget); }
            else if (this.fileBrowser.path) { this.fetchFiles(this.fileBrowser.path); }
          }
          if (failures.length) {
            this.fileUpload.error = `${failures.length} failed — ${failures.join("; ")}`;
          }
          // Reset the file input so re-selecting the same file fires @change again.
          if (event.target && event.target.value !== undefined) { event.target.value = ""; }
        },
        _startFileBrowserResize(e, sidebar) {
          this.fileBrowser._resizing = true;
          const startX = e.clientX;
          const startW = sidebar.offsetWidth;
          const container = sidebar.parentElement;
          const maxW = container.offsetWidth * 0.6;
          const onMove = (ev) => {
            const newW = Math.max(150, Math.min(maxW, startW + ev.clientX - startX));
            sidebar.style.flex = '0 0 ' + newW + 'px';
          };
          const onUp = () => {
            this.fileBrowser._resizing = false;
            document.removeEventListener('mousemove', onMove);
            document.removeEventListener('mouseup', onUp);
          };
          document.addEventListener('mousemove', onMove);
          document.addEventListener('mouseup', onUp);
        },

        // ── Tasks tab fetches ─────────────────────────────────────
        async fetchTasks() {
          this.startFetch("tasks");
          try {
            const resp = await fetchApi("/api/genesis/tasks?include_completed=true&limit=50");
            if (resp && resp.ok) {
              const data = await resp.json();
              this.taskList = data.tasks || [];
              this.taskActive = data.active || {};
              this.finishFetch("tasks");
            } else {
              this.failFetch("tasks", "Tasks endpoint returned an error");
            }
          } catch (e) {
            console.warn("Tasks fetch failed:", e);
            this.failFetch("tasks", "Failed to fetch tasks");
          }
        },
        async fetchTaskDetail(taskId) {
          if (this.taskExpanded === taskId) { this.taskExpanded = null; this.taskDetail = null; this.taskDetailSteps = []; this.taskTimeline = []; this.taskLinkedFollowUps = []; return; }
          this.taskExpanded = taskId;
          try {
            const resp = await fetchApi(`/api/genesis/tasks/${taskId}`);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.taskDetail = data.task;
              this.taskDetailSteps = data.steps || [];
              this.taskTimeline = data.timeline || [];
              this.taskLinkedFollowUps = data.linked_follow_ups || [];
            }
          } catch (e) { console.warn("Task detail fetch failed:", e); }
        },
        phaseColor(phase) {
          const colors = {
            pending: '#616161', dispatching: '#546e7a', observing: '#78909c', reviewing: '#7e57c2',
            planning: '#9e9e9e', executing: '#2196F3', verifying: '#ab47bc',
            synthesizing: '#26a69a', delivering: '#66bb6a', completed: '#66bb6a',
            failed: '#ef9a9a', cancelled: '#9e9e9e', blocked: '#ffa726', paused: '#ffa726',
          };
          return colors[phase?.toLowerCase()] || '#9e9e9e';
        },
        async taskAction(taskId, action) {
          try {
            await fetchApi(`/api/genesis/tasks/${taskId}/${action}`, { method: "POST" });
            await this.fetchTasks();
            if (this.taskExpanded === taskId) await this.fetchTaskDetail(taskId);
          } catch (e) { console.warn(`Task ${action} failed:`, e); }
        },

        // ── Work tab fetches ──────────────────────────────────────
        async fetchWorkSessions() {
          this.startFetch("workSessions");
          try {
            const resp = await fetchApi(`/api/genesis/work?type=session&view=${this.sessionsView}&limit=50`);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.sessionsList = data.items || [];
              this.finishFetch("workSessions");
            } else {
              this.failFetch("workSessions", "Work endpoint returned an error");
            }
          } catch (e) {
            console.warn("Work sessions fetch failed:", e);
            this.failFetch("workSessions", "Failed to fetch work sessions");
          }
        },

        // ── Observations tab fetches ─────────────────────────────
        async fetchZeroDrop() {
          // A monotonic token, because responses can land out of order. Two
          // requests overlap whenever one outlives the 60s interval, or when a
          // tab exit and re-entry fires a fresh one while the previous is still
          // in flight. Without this the SLOWER, OLDER response wins simply by
          // arriving last — and then stamps `lastSuccess` with the current
          // time, so the stale board it just installed reads as
          // transport-healthy and the stale banner never appears. A board whose
          // whole claim is that its number is current cannot let arrival order
          // decide which number that is.
          const token = (this._zeroDropFetchToken = (this._zeroDropFetchToken || 0) + 1);
          this.startFetch("zeroDrop");
          try {
            const resp = await fetchApi("/api/genesis/zero-drop");
            if (resp && resp.ok) {
              const payload = await resp.json();
              // Superseded: a NEWER request exists, so its result should win.
              // Installing this older payload would let arrival order decide
              // which board is on screen, and `finishFetch` would then stamp
              // `lastSuccess` with now — so the older board would read as
              // current. Dropping it costs one poll interval of staleness.
              if (token !== this._zeroDropFetchToken) return;
              this.zeroDropView = payload;
              this._zeroDropSucceededToken = token;
              this.finishFetch("zeroDrop");
            } else if (!this._newerRequestSucceeded(token)) {
              this.failFetch("zeroDrop", "Zero-drop endpoint returned an error");
            }
          } catch (e) {
            console.warn("Zero-drop fetch failed:", e);
            if (!this._newerRequestSucceeded(token)) {
              this.failFetch("zeroDrop", "Failed to fetch the zero-drop view");
            }
          }
        },

        // A FAILURE is only discardable once a newer request has actually
        // produced a board — never merely because one has STARTED.
        //
        // The two are a poll interval apart and the difference is the whole
        // defect. `_zeroDropFetchToken` increments when a request begins, so
        // suppressing on it means: request A fails slowly (a hung connection,
        // or `fetchApi`'s shared backoff sitting near its 60-62s ceiling), the
        // 60s poll has already started request B, A returns here, sees a newer
        // token and discards a real failure. B then does the same to C. Nothing
        // ever reaches `failFetch`, `refreshFailing` stays false, and the badge
        // shows an arbitrarily old count for the whole outage — which is
        // precisely the failure the badge was changed to prevent.
        //
        // Keyed on a completed success instead, the suppression still does its
        // one legitimate job: an older request that fails after a newer one has
        // already installed a board must not mark a healthy transport broken.
        _newerRequestSucceeded(token) {
          return (this._zeroDropSucceededToken || 0) > token;
        },

        // ── Board tab (#4510) ─────────────────────────────────────
        // Same out-of-order guard as fetchZeroDrop, on the board's own tokens.
        async fetchBoard() {
          const token = (this._boardFetchToken = (this._boardFetchToken || 0) + 1);
          this.startFetch("board");
          try {
            const resp = await fetchApi("/api/genesis/board");
            if (resp && resp.ok) {
              const payload = await resp.json();
              // A read the backend itself reports as failed (heartbeats
              // unreadable, runtime restarting) is a failed REFRESH once a good
              // board is on screen: keep that board and say refresh is failing,
              // never replace it and read as healthy. Checked BEFORE the
              // supersession guard: like the HTTP and thrown failures below, it
              // is discarded only once a newer request has SUCCEEDED, never
              // because one has merely started (see _newerRequestSucceeded).
              if (payload?.status !== "ok" && this.boardView?.status === "ok") {
                if (!this._boardNewerRequestSucceeded(token)) {
                  this.failFetch("board", payload?.reason || "Board read failed");
                }
                return;
              }
              if (token !== this._boardFetchToken) return;
              this.boardView = payload;
              this._boardSucceededToken = token;
              this.finishFetch("board");
            } else if (!this._boardNewerRequestSucceeded(token)) {
              this.failFetch("board", "Board endpoint returned an error");
            }
          } catch (e) {
            console.warn("Board fetch failed:", e);
            if (!this._boardNewerRequestSucceeded(token)) {
              this.failFetch("board", "Failed to fetch the board");
            }
          }
        },

        // A failure is discardable only once a NEWER request has installed a
        // board, never merely started one (see _newerRequestSucceeded).
        _boardNewerRequestSucceeded(token) {
          return (this._boardSucceededToken || 0) > token;
        },

        // A count for the Board tab: a missing value is "unknown", never 0.
        boardNum(value) {
          return typeof value === "number" ? String(value) : "unknown";
        },

        // The tick's `writes` block (#4400) as one line. A summary from before
        // the writes existed has none, and says so rather than showing zeros.
        boardWrites(w) {
          if (w == null) return "not reported";
          if (w.unavailable) return "unavailable: " + w.unavailable;
          // An empty block is what a write phase that failed outright leaves.
          if (Object.keys(w).length === 0) return "write phase failed (see last error)";
          const n = (x) => this.boardNum(x);
          if (w.dry_run) {
            return "dry run, nothing written: would set " + n(w.would_set_status) + " Status, add at most "
              + n(w.would_add_at_most) + ", link " + n(w.would_link);
          }
          return "added " + n(w.added) + ", Status set " + n(w.status_set) + ", links set " + n(w.links_set)
            + ", failed " + n(w.failed) + " · budget left " + n(w.budget_left)
            + (w.stopped_on ? " · stopped on " + w.stopped_on : "");
        },

        // A server-reported age advanced by the time since that payload loaded,
        // so an age retained through failing refreshes keeps counting.
        retainedAge(name, seconds) {
          const loaded = this.fetchState[name]?.lastSuccess;
          if (typeof seconds !== "number" || !loaded) return seconds;
          return seconds + Math.max(0, this.now - loaded) / 1000;
        },

        // Minutes since a panel's last good load, against the reactive clock.
        minutesSinceLoad(name) {
          const loaded = this.fetchState[name]?.lastSuccess;
          return loaded ? Math.round(Math.max(0, this.now - loaded) / 60000) : null;
        },

        // Seconds as a short age ("42s", "7m", "3h"); unknown when absent.
        boardAge(seconds) {
          if (typeof seconds !== "number") return "unknown";
          if (seconds < 120) return Math.round(seconds) + "s";
          if (seconds < 7200) return Math.round(seconds / 60) + "m";
          return Math.round(seconds / 3600) + "h";
        },

        async fetchObservations() {
          this.startFetch("observations");
          try {
            const f = this.observationsFilters;
            const params = new URLSearchParams();
            params.set("limit", "50");
            if (this.observationsView === 'unresolved') params.set("resolved", "false");
            if (f.priority) params.set("priority", f.priority);
            if (f.type) params.set("type", f.type);
            if (f.source) params.set("source", f.source);
            const resp = await fetchApi(`/api/genesis/observations?${params}`);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.observationsList = data.observations || [];
              this.observationsHasMore = data.has_more || false;
              this.finishFetch("observations");
            } else {
              this.failFetch("observations", "Observations endpoint returned an error");
            }
          } catch (e) {
            console.warn("Observations fetch failed:", e);
            this.failFetch("observations", "Failed to fetch observations");
          }
        },
        async fetchObservationsSummary() {
          try {
            const resp = await fetchApi("/api/genesis/observations/summary");
            if (resp && resp.ok) {
              this.observationsCounts = await resp.json();
            }
          } catch (e) { console.warn("Observations summary fetch failed:", e); }
        },
        async fetchObservationsFilters() {
          try {
            const resp = await fetchApi("/api/genesis/observations/filters");
            if (resp && resp.ok) {
              this.observationsAvailableFilters = await resp.json();
            }
          } catch (e) { console.warn("Observations filters fetch failed:", e); }
        },
        async resolveObservation(id, notes) {
          this.observationsResolving = { ...this.observationsResolving, [id]: true };
          try {
            const resp = await fetchApi(`/api/genesis/observations/${id}/resolve`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ notes: notes || "" }),
            });
            if (resp && resp.ok) {
              await this.fetchObservations();
              await this.fetchObservationsSummary();
            }
          } catch (e) { console.warn("Resolve failed:", e); }
          finally { const { [id]: _, ...rest } = this.observationsResolving; this.observationsResolving = rest; }
        },
        async markObservationRead(id) {
          this.observationsMarkingRead = { ...this.observationsMarkingRead, [id]: true };
          try {
            const resp = await fetchApi(`/api/genesis/observations/${id}/mark-read`, {
              method: "POST",
            });
            if (resp && resp.ok) {
              const obs = this.observationsList.find(o => o.id === id);
              if (obs) {
                obs.surfaced_at = new Date().toISOString();
                if (obs.status === 'new') obs.status = 'read';
              }
              await this.fetchObservationsSummary();
            }
          } catch (e) { console.warn("Mark read failed:", e); }
          finally { const { [id]: _, ...rest } = this.observationsMarkingRead; this.observationsMarkingRead = rest; }
        },
        async batchObservationsAction(action) {
          const ids = Object.keys(this.observationsBatchIds).filter(k => this.observationsBatchIds[k]);
          if (!ids.length) return;
          try {
            const resp = await fetchApi("/api/genesis/observations/batch", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ action, ids }),
            });
            if (resp && resp.ok) {
              this.observationsBatchIds = {};
              await this.fetchObservations();
              await this.fetchObservationsSummary();
            }
          } catch (e) { console.warn("Batch action failed:", e); }
        },
        toggleObservationBatch(id) {
          if (this.observationsBatchIds[id]) {
            const { [id]: _, ...rest } = this.observationsBatchIds;
            this.observationsBatchIds = rest;
          } else {
            this.observationsBatchIds = { ...this.observationsBatchIds, [id]: true };
          }
        },
        get observationsBatchCount() {
          return Object.keys(this.observationsBatchIds).filter(k => this.observationsBatchIds[k]).length;
        },

        // ── Follow-ups cockpit tab ───────────────────────────────
        async fetchCockpit() {
          this.startFetch("cockpit");
          try {
            const f = this.cockpitFilters;
            const params = new URLSearchParams();
            if (f.kind) params.set("kind", f.kind);
            if (f.domain) params.set("domain", f.domain);
            if (f.status) params.set("status", f.status);
            if (f.source) params.set("source", f.source);
            if (f.search) params.set("search", f.search);
            params.set("sort", this.cockpitSort);
            params.set("hide_done", this.cockpitHideDone ? "1" : "0");
            params.set("page", String(this.cockpitPage));
            params.set("page_size", String(this.cockpitPageSize));
            const resp = await fetchApi(`/api/genesis/follow-ups/cockpit?${params}`);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.cockpitList = data.items || [];
              this.cockpitTotal = data.total || 0;
              this.finishFetch("cockpit");
            } else {
              this.failFetch("cockpit", "Cockpit endpoint returned an error");
            }
          } catch (e) {
            console.warn("Cockpit fetch failed:", e);
            this.failFetch("cockpit", "Failed to fetch follow-ups");
          }
        },
        async fetchCockpitFilters() {
          try {
            const resp = await fetchApi("/api/genesis/follow-ups/filters");
            if (resp && resp.ok) { this.cockpitAvailableFilters = await resp.json(); }
          } catch (e) { console.warn("Cockpit filters fetch failed:", e); }
        },
        cockpitApplyFilter() {
          this.cockpitPage = 1;   // reset paging whenever a filter changes
          this.fetchCockpit();
        },
        get cockpitTotalPages() {
          return Math.max(1, Math.ceil(this.cockpitTotal / this.cockpitPageSize));
        },
        cockpitPrevPage() {
          if (this.cockpitPage > 1) { this.cockpitPage--; this.fetchCockpit(); }
        },
        cockpitNextPage() {
          if (this.cockpitPage < this.cockpitTotalPages) { this.cockpitPage++; this.fetchCockpit(); }
        },
        async _cockpitMutate(id, path, body) {
          this.cockpitMutating = { ...this.cockpitMutating, [id]: true };
          try {
            const resp = await fetchApi(`/api/genesis/follow-ups/${id}${path}`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body || {}),
            });
            if (resp && resp.ok) { await this.fetchCockpit(); return true; }
          } catch (e) { console.warn("Cockpit mutate failed:", e); }
          finally { const { [id]: _, ...rest } = this.cockpitMutating; this.cockpitMutating = rest; }
          return false;
        },
        cockpitDone(id) { return this._cockpitMutate(id, '/done', {}); },
        cockpitPin(id, pinned) { return this._cockpitMutate(id, '/pin', { pinned }); },
        cockpitSetPriority(id, priority) { return this._cockpitMutate(id, '/priority', { priority }); },
        cockpitMoveKind(id, kind) { return this._cockpitMutate(id, '/kind', { kind }); },
        cockpitSetDomain(id, d) {
          const domain = (d === '__clear__') ? '' : d;
          return this._cockpitMutate(id, '/domain', { domain });
        },
        cockpitDelete(id) {
          if (!confirm('Delete this follow-up forever? This cannot be undone.')) return;
          return this._cockpitMutate(id, '/delete', {});
        },
        async cockpitBatch(action) {
          const ids = Object.keys(this.cockpitBatchIds).filter(k => this.cockpitBatchIds[k]);
          if (!ids.length) return;
          if (action === 'delete' && !confirm(`Delete ${ids.length} follow-up(s) forever? This cannot be undone.`)) return;
          try {
            const resp = await fetchApi("/api/genesis/follow-ups/batch", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ action, ids }),
            });
            if (resp && resp.ok) { this.cockpitBatchIds = {}; await this.fetchCockpit(); }
          } catch (e) { console.warn("Cockpit batch failed:", e); }
        },
        toggleCockpitBatch(id) {
          if (this.cockpitBatchIds[id]) {
            const { [id]: _, ...rest } = this.cockpitBatchIds;
            this.cockpitBatchIds = rest;
          } else {
            this.cockpitBatchIds = { ...this.cockpitBatchIds, [id]: true };
          }
        },
        get cockpitBatchCount() {
          return Object.keys(this.cockpitBatchIds).filter(k => this.cockpitBatchIds[k]).length;
        },

        // ── Traces tab (trace waterfall) ─────────────────────────
        SPAN_KIND_COLORS: {
          operation: '#60a5fa',   // blue
          llm: '#a78bfa',         // purple
          tool: '#34d399',        // green (populated after the cc-span deploy)
          cc_session: '#fb923c',  // orange
          internal: '#94a3b8',    // gray
          recall: '#38bdf8',      // cyan (reserved)
          executor: '#fbbf24',    // amber (reserved)
        },
        spanKindColor(kind) { return this.SPAN_KIND_COLORS[kind] || '#888'; },
        formatUs(us) {
          if (us == null) return '·';
          if (us < 1000) return `${us}µs`;
          if (us < 1000000) return `${(us / 1000).toFixed(us < 10000 ? 1 : 0)}ms`;
          return `${(us / 1000000).toFixed(2)}s`;
        },
        computeWaterfall(spans) {
          if (!spans || !spans.length) return { rows: [], traceStart: 0, traceTotal: 0 };
          const spanEnd = (s) => (s.end_unix_us != null) ? s.end_unix_us
            : (s.duration_us != null) ? s.start_unix_us + s.duration_us
            : s.start_unix_us;
          // Loop (not Math.min(...spread)) — a trace can carry many spans.
          let traceStart = spans[0].start_unix_us, traceEnd = spanEnd(spans[0]);
          for (const s of spans) {
            if (s.start_unix_us < traceStart) traceStart = s.start_unix_us;
            const e = spanEnd(s);
            if (e > traceEnd) traceEnd = e;
          }
          const traceTotal = traceEnd - traceStart;
          const MIN_W = 0.6;  // % floor so sub-ms spans stay visible
          const rows = spans.map(s => {
            const e = spanEnd(s);
            const isPoint = e <= s.start_unix_us;  // zero effective width → tick (covers NULL end/duration AND duration=0)
            let offset, width;
            if (traceTotal <= 0) {
              offset = 0;
              width = isPoint ? 0 : 100;  // degenerate: all spans at one instant
            } else {
              offset = (s.start_unix_us - traceStart) / traceTotal * 100;
              width = (e - s.start_unix_us) / traceTotal * 100;
              offset = Math.min(100, Math.max(0, offset));  // clamp clock skew
              if (isPoint) {
                width = 0;  // rendered as a tick, not a bar
              } else {
                width = Math.max(MIN_W, width);  // floor so sub-ms bars stay visible
                // Keep the floored bar inside the track by shifting it left,
                // not shrinking it (shrinking would re-violate the MIN_W floor).
                if (offset + width > 100) offset = Math.max(0, 100 - width);
              }
            }
            return { ...s, offsetPct: offset, widthPct: width, isPoint };
          });
          return { rows, traceStart, traceTotal };
        },
        async fetchSpansRecent() {
          try {
            const resp = await fetchApi("/api/genesis/spans/recent?limit=50");
            if (resp && resp.ok) {
              const data = await resp.json();
              this.tracesList = data.traces || [];
            }
          } catch (e) { console.warn("Traces recent fetch failed:", e); }
        },
        async fetchTraceDetail(traceId) {
          // Toggle collapse when clicking the already-open trace.
          if (this.tracesExpanded === traceId) {
            this.tracesExpanded = null;
            this.tracesSpanExpanded = null;
            this.tracesLoadingTrace = false;
            this.tracesWaterfall = { rows: [], traceStart: 0, traceTotal: 0 };
            return;
          }
          // Token so a slow/stale fetch can't clobber a newer selection.
          const reqId = (this._traceReq || 0) + 1;
          this._traceReq = reqId;
          this.tracesExpanded = traceId;
          this.tracesSpanExpanded = null;
          this.tracesWaterfall = { rows: [], traceStart: 0, traceTotal: 0 };
          this.tracesLoadingTrace = true;
          try {
            const resp = await fetchApi(`/api/genesis/spans/trace/${traceId}`);
            if (reqId !== this._traceReq) return;  // superseded by a newer click
            if (resp && resp.ok) {
              const data = await resp.json();
              if (reqId !== this._traceReq) return;
              this.tracesWaterfall = this.computeWaterfall(data.spans || []);
            } else {
              this.tracesWaterfall = { rows: [], traceStart: 0, traceTotal: 0 };
            }
          } catch (e) {
            console.warn("Trace detail fetch failed:", e);
            if (reqId === this._traceReq) this.tracesWaterfall = { rows: [], traceStart: 0, traceTotal: 0 };
          } finally {
            if (reqId === this._traceReq) this.tracesLoadingTrace = false;
          }
        },

        // ── Autonomy tab fetches ──────────────────────────────────
        async fetchAutonomyGrants() {
          this.startFetch("autonomyGrants");
          try {
            const resp = await fetchApi("/api/genesis/autonomy/grants");
            if (resp && resp.ok) {
              const data = await resp.json();
              this.autonomyGrants = data.grants || [];
              this.finishFetch("autonomyGrants");
            } else {
              this.failFetch("autonomyGrants", "Grants endpoint returned an error");
            }
          } catch (e) {
            console.warn("Autonomy grants fetch failed:", e);
            this.failFetch("autonomyGrants", "Failed to fetch autonomy grants");
          }
        },
        async fetchAutonomySends() {
          this.startFetch("autonomySends");
          try {
            const resp = await fetchApi("/api/genesis/autonomy/sends?limit=100");
            if (resp && resp.ok) {
              const data = await resp.json();
              this.autonomySends = data.sends || [];
              this.finishFetch("autonomySends");
            } else {
              this.failFetch("autonomySends", "Sends endpoint returned an error");
            }
          } catch (e) {
            console.warn("Autonomy sends fetch failed:", e);
            this.failFetch("autonomySends", "Failed to fetch autonomy sends");
          }
        },
        async refreshAutonomy() {
          this.autonomyLoading = true;
          try {
            await Promise.all([this.fetchAutonomyGrants(), this.fetchAutonomySends()]);
          } finally { this.autonomyLoading = false; }
        },
        async flagAutonomousSend(sendId) {
          this.autonomyFlagging = { ...this.autonomyFlagging, [sendId]: true };
          try {
            const resp = await fetchApi(`/api/genesis/autonomy/sends/${sendId}/flag`, {
              method: "POST",
            });
            if (resp && resp.ok) {
              // Flagging records a correction that demotes the cell, so refresh
              // both the sends log and the standing-autonomy grants list.
              await this.fetchAutonomySends();
              await this.fetchAutonomyGrants();
            }
          } catch (e) { console.warn("Flag autonomous send failed:", e); }
          finally { const { [sendId]: _, ...rest } = this.autonomyFlagging; this.autonomyFlagging = rest; }
        },

        // ── Comms fetches (on Chat tab) ──────────────────────────
        async fetchComms() {
          this.startFetch("comms");
          try {
            const resp = await fetchApi(`/api/genesis/comms?view=${this.commsView}&limit=30`);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.commsOutreach = data.outreach || [];
              this.commsProposals = data.proposals || [];
              this.commsInformational = data.informational || [];
              this.commsPendingApprovals = data.pending_approvals || [];
              this.commsCounts = data.counts || {};
              this.finishFetch("comms");
            } else {
              this.failFetch("comms", "Comms endpoint returned an error");
            }
          } catch (e) {
            console.warn("Comms fetch failed:", e);
            this.failFetch("comms", "Failed to fetch comms");
          }
        },
        async resolveCommsProposal(proposalId, status, userResponse) {
          try {
            // Pin the resolve to the revision we rendered (optimistic-concurrency
            // guard). Looked up from the same list the card renders; omit if not
            // found → server resolves unguarded (as before this PR).
            const prop = (this.commsProposals || []).find((p) => p.id === proposalId);
            const payload = { status, user_response: userResponse || "" };
            if (prop && prop.revision_num != null) payload.revision_num = prop.revision_num;
            const resp = await fetchApi(`/api/genesis/comms/proposals/${proposalId}/resolve`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload),
            });
            if (resp && resp.status === 409) {
              // Revised since rendered — surface a re-review prompt and refresh.
              let msg = "This proposal was revised — re-review before resolving.";
              try { const d = await resp.json(); if (d && d.message) msg = d.message; } catch {}
              this.commsResolveError = msg;
            } else {
              this.commsResolveError = '';
            }
            this.commsRejectingId = null;
            this.commsRejectReason = '';
            await this.fetchComms();
          } catch (e) { console.warn("Proposal resolve failed:", e); }
        },

        // ── Memory tab fetches ────────────────────────────────────
        async fetchMemoryRecent() {
          this.memoryRecent.loading = true;
          try {
            const resp = await fetchApi("/api/genesis/memory/recent?limit=50");
            if (resp && resp.ok) {
              const data = await resp.json();
              this.memoryRecent.items = data.memories || [];
              this.memoryRecent.total = data.total || 0;
            }
          } catch (e) { console.warn("Memory recent failed:", e); }
          this.memoryRecent.loading = false;
        },
        async fetchMemoryStats() {
          try {
            const resp = await fetchApi("/api/genesis/memory/stats");
            if (resp && resp.ok) { this.memoryStats = await resp.json(); }
          } catch (e) { console.warn("Memory stats failed:", e); }
        },
        async fetchMemoryIntegrity() {
          try {
            const resp = await fetchApi("/api/genesis/memory/integrity");
            if (resp && resp.ok) { this.memoryIntegrity = await resp.json(); }
          } catch (e) { console.warn("Memory integrity failed:", e); }
        },
        async searchMemory() {
          if (!this.memorySearch.query.trim()) return;
          this.memorySearch.loading = true;
          try {
            const resp = await fetchApi(`/api/genesis/memory/search?q=${encodeURIComponent(this.memorySearch.query)}&limit=30`);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.memorySearch.results = data.results || [];
            }
          } catch (e) { console.warn("Memory search failed:", e); }
          this.memorySearch.loading = false;
        },
        async viewMemoryDetail(memId) {
          try {
            const resp = await fetchApi(`/api/genesis/memory/${memId}`);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.memoryDetail = data.memory;
            }
          } catch (e) { console.warn("Memory detail failed:", e); }
        },
        async deleteMemory(memId) {
          try {
            await fetchApi(`/api/genesis/memory/${memId}`, { method: "DELETE" });
            this.memoryDetail = null;
            await this.fetchMemoryRecent();
            await this.fetchMemoryStats();
          } catch (e) { console.warn("Memory delete failed:", e); }
        },

        // ── Knowledge tab fetches ──────────────────────────────────
        async fetchKnowledgeRecent() {
          this.startFetch("knowledgeRecent");
          try {
            const resp = await fetchApi("/api/genesis/knowledge/recent?limit=50");
            if (resp && resp.ok) {
              const data = await resp.json();
              this.knowledgeRecent = data.units || [];
              this.finishFetch("knowledgeRecent");
            } else {
              this.failFetch("knowledgeRecent", "Knowledge-recent endpoint returned an error");
            }
          } catch (e) {
            console.warn("Knowledge recent failed:", e);
            this.failFetch("knowledgeRecent", "Failed to fetch recent knowledge");
          }
        },
        async fetchKnowledgeStats() {
          try {
            const resp = await fetchApi("/api/genesis/knowledge/stats");
            if (resp && resp.ok) { this.knowledgeStats = await resp.json(); }
          } catch (e) { console.warn("Knowledge stats failed:", e); }
        },
        // ── Tracked repositories (recon watchlist) ──────────────────
        async fetchWatchlist() {
          this.startFetch("watchlist");
          try {
            const resp = await fetchApi("/api/genesis/recon/watchlist");
            if (resp && resp.ok) {
              this.watchlistEntries = (await resp.json()).entries || [];
              this.finishFetch("watchlist");
            } else {
              this.failFetch("watchlist", "Watchlist endpoint returned an error");
            }
          } catch (e) {
            console.warn("Watchlist fetch failed:", e);
            this.failFetch("watchlist", "Failed to fetch watchlist");
          }
        },
        async addWatchlistRepo() {
          this.watchlistSaving = true; this.watchlistMsg = null;
          try {
            const f = this.watchlistForm;
            const body = {
              name: f.name, repo: f.repo, priority: f.priority,
              track: f.track.split(',').map(t => t.trim()).filter(Boolean),
            };
            if (f.notes) body.notes = f.notes;
            const resp = await fetchApi("/api/genesis/recon/watchlist", {
              method: "POST", headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body),
            });
            const data = resp ? await resp.json() : null;
            if (resp && resp.ok) {
              this.watchlistMsg = { ok: true, text: "Added " + data.repo };
              f.name = ''; f.repo = ''; f.notes = '';
              this.fetchWatchlist();
            } else {
              this.watchlistMsg = { ok: false, text: (data && (data.error || (data.details || []).join('; '))) || "Add failed" };
            }
          } catch (e) {
            this.watchlistMsg = { ok: false, text: String(e) };
          } finally { this.watchlistSaving = false; }
        },
        async toggleWatchlistRepo(repo, disabled) {
          try {
            const resp = await fetchApi("/api/genesis/recon/watchlist/disable", {
              method: "POST", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ repo, disabled }),
            });
            if (resp && resp.ok) { this.fetchWatchlist(); }
            else { const d = resp ? await resp.json() : null; this.watchlistMsg = { ok: false, text: (d && d.error) || "Update failed" }; }
          } catch (e) { this.watchlistMsg = { ok: false, text: String(e) }; }
        },
        async removeWatchlistRepo(repo) {
          if (!await this.showConfirm("Remove repository", "Remove " + repo + " from tracked repositories?")) return;
          try {
            const resp = await fetchApi("/api/genesis/recon/watchlist", {
              method: "DELETE", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ repo }),
            });
            if (resp && resp.ok) { this.fetchWatchlist(); }
            else { const d = resp ? await resp.json() : null; this.watchlistMsg = { ok: false, text: (d && d.error) || "Remove failed" }; }
          } catch (e) { this.watchlistMsg = { ok: false, text: String(e) }; }
        },
        async searchKnowledge() {
          if (!this.knowledgeQuery.trim()) return;
          try {
            const resp = await fetchApi(`/api/genesis/knowledge/search?q=${encodeURIComponent(this.knowledgeQuery)}&limit=30`);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.knowledgeSearchResults = data.results || [];
            }
          } catch (e) { console.warn("Knowledge search failed:", e); }
        },
        async viewKnowledgeDetail(unitId) {
          try {
            const resp = await fetchApi(`/api/genesis/knowledge/${unitId}`);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.knowledgeDetail = data.unit;
            }
          } catch (e) { console.warn("Knowledge detail failed:", e); }
        },
        async deleteKnowledge(unitId) {
          try {
            await fetchApi(`/api/genesis/knowledge/${unitId}`, { method: "DELETE" });
            this.knowledgeDetail = null;
            await this.fetchKnowledgeRecent();
            await this.fetchKnowledgeStats();
          } catch (e) { console.warn("Knowledge delete failed:", e); }
        },

        // ── Calibration tab ────────────────────────────────────────
        async fetchCalibration() {
          try {
            const params = new URLSearchParams({
              lane: this.calibrationLane,
              window: this.calibrationWindow,
            });
            const resp = await fetchApi(`/api/genesis/calibration?${params}`);
            if (resp && resp.ok) {
              const data = await resp.json();
              this.calibrationCells = data.cells || [];
              this.calibrationSummary = data.summary || null;
            }
          } catch (e) { console.warn("Calibration fetch failed:", e); }
        },

        // ── References tab ─────────────────────────────────────────
        async fetchReferenceList() {
          try {
            const resp = await fetchApi("/api/genesis/references/list");
            if (resp && resp.ok) {
              const data = await resp.json();
              this.referenceByKind = data.by_kind || {};
              this.referenceTotal = data.total || 0;
            }
          } catch (e) { console.warn("Reference list failed:", e); }
        },
        async fetchReferenceStats() {
          try {
            const resp = await fetchApi("/api/genesis/references/stats");
            if (resp && resp.ok) { this.referenceStats = await resp.json(); }
          } catch (e) { console.warn("Reference stats failed:", e); }
          if (!this.referenceKinds.length) { await this.fetchReferenceKinds(); }
        },
        async fetchReferenceKinds() {
          try {
            const resp = await fetchApi("/api/genesis/references/kinds");
            if (resp && resp.ok) { this.referenceKinds = (await resp.json()).kinds || []; }
          } catch (e) { console.warn("Reference kinds failed:", e); }
        },
        async searchReferences() {
          if (!this.referenceQuery.trim()) { this.referenceSearchResults = []; return; }
          try {
            const kind = this.referenceKindFilter ? `&kind=${encodeURIComponent(this.referenceKindFilter)}` : "";
            const resp = await fetchApi(`/api/genesis/references/search?q=${encodeURIComponent(this.referenceQuery)}${kind}`);
            if (resp && resp.ok) { this.referenceSearchResults = (await resp.json()).results || []; }
          } catch (e) { console.warn("Reference search failed:", e); }
        },
        async viewReferenceDetail(id) {
          // Opening another reference forgets what the open one revealed.
          const prev = this._detailId ?? (this.referenceDetail && this.referenceDetail.id);
          if (prev && prev !== id) { this.hideReference(prev); }
          const seq = ++this._detailSeq;
          this._detailId = id;
          try {
            const resp = await fetchApi(`/api/genesis/references/${id}`);
            if (seq !== this._detailSeq) return;  // closed or superseded meanwhile
            if (resp && resp.ok) {
              const data = await resp.json();
              if (seq !== this._detailSeq) return;
              this.referenceDetail = data.reference;
              return;
            }
          } catch (e) { console.warn("Reference detail failed:", e); }
          // A failed load leaves the shown reference (if any) as the open one.
          if (seq === this._detailSeq) this._detailId = this.referenceDetail ? this.referenceDetail.id : null;
        },
        async revealReference(id) {
          const token = ++this._revealSeq;
          this.revealTokens = { ...this.revealTokens, [id]: token };
          const errors = { ...this.revealErrors };
          delete errors[id];
          this.revealErrors = errors;
          try {
            const resp = await fetchApi(`/api/genesis/references/${id}/reveal`, { method: "POST" });
            if (this.revealTokens[id] !== token) return;  // hidden or superseded meanwhile
            if (resp && resp.ok) {
              const data = await resp.json();
              if (this.revealTokens[id] !== token) return;
              this.revealedValues = { ...this.revealedValues, [id]: data.value ?? "" };
              this.revealedDescriptions = { ...this.revealedDescriptions, [id]: data.description ?? "" };
            } else if (resp && resp.status === 409) {
              const data = await resp.json().catch(() => ({}));
              if (this.revealTokens[id] !== token) return;
              this.revealErrors = { ...this.revealErrors, [id]: data.error || "This reference's value is missing" };
            }
          } catch (e) { console.warn("Reference reveal failed:", e); }
        },
        hideReference(id) {
          // Everything the reveal holds for this reference goes, including a
          // request still in flight (its token no longer matches).
          for (const key of ["revealedValues", "revealedDescriptions", "revealTokens", "revealErrors"]) {
            const copy = { ...this[key] };
            delete copy[id];
            this[key] = copy;
          }
        },
        closeReferenceDetail() {
          if (this.referenceDetail) this.hideReference(this.referenceDetail.id);
          if (this._detailId) this.hideReference(this._detailId);
          this._detailSeq++;
          this._detailId = null;
          this.referenceDetail = null;
        },
        async copyReferenceValue(id) {
          const v = this.revealedValues[id];
          if (v != null) {
            try { await navigator.clipboard.writeText(v); } catch (e) { console.warn("clipboard failed:", e); }
          }
        },
        async deleteReference(id) {
          const ok = await this.showConfirm(
            "Delete reference?",
            "This permanently removes the entry and its vector. This cannot be undone.",
          );
          if (!ok) return;
          this.hideReference(id);
          try {
            await fetchApi(`/api/genesis/references/${id}`, { method: "DELETE" });
            // Only the deleted reference's detail is closed: another reference
            // opened while the DELETE was pending keeps its view and request.
            if (this._detailId === id) {
              this._detailSeq++;
              this._detailId = null;
            }
            if (this.referenceDetail && this.referenceDetail.id === id) this.referenceDetail = null;
            this.hideReference(id);
            this.referenceSearchResults = this.referenceSearchResults.filter(r => r.id !== id);
            await this.fetchReferenceList();
            await this.fetchReferenceStats();
          } catch (e) { console.warn("Reference delete failed:", e); }
        },
        _provenanceColor(sp) {
          if (sp === "reference_store") return "var(--color-primary)";
          if (sp === "extraction_job") return "var(--color-warning-text)";
          return "var(--color-text-secondary)";
        },
        _provenanceLabel(sp) {
          if (sp === "reference_store") return "verified";
          if (sp === "extraction_job") return "auto-captured";
          return sp || "unknown";
        },


        // ── Knowledge upload methods ────────────────────────────
        async handleKnowledgeFileDrop(event) {
          event.preventDefault();
          this.knowledgeUpload.dragging = false;
          const files = event.dataTransfer?.files || event.target?.files;
          if (!files || files.length === 0) return;
          await this._uploadKnowledgeFile(files[0]);
        },
        async _uploadKnowledgeFile(file) {
          this.knowledgeUpload.error = null;
          this.knowledgeUpload.uploading = true;
          try {
            const form = new FormData();
            form.append("file", file);
            const resp = await fetch("/api/genesis/knowledge/upload", { method: "POST", body: form });
            if (!resp.ok) {
              const err = await resp.json().catch(() => ({}));
              throw new Error(err.error || `Upload failed (${resp.status})`);
            }
            const data = await resp.json();
            this.knowledgeUpload.file = { name: data.filename, size: data.file_size, mime: data.mime_type };
            this.knowledgeUpload.uploadId = data.upload_id;
            this.knowledgeUpload.confirm = true;
            this.knowledgeUpload.uploading = false;
            // Fetch taxonomy for autocomplete
            await this.fetchKnowledgeTaxonomy();
          } catch (e) {
            this.knowledgeUpload.uploading = false;
            this.knowledgeUpload.error = e.message;
          }
        },
        async fetchKnowledgeTaxonomy() {
          try {
            const resp = await fetchApi("/api/genesis/knowledge/taxonomy");
            if (resp && resp.ok) { this.knowledgeTaxonomy = await resp.json(); }
          } catch (e) { console.warn("Taxonomy fetch failed:", e); }
        },
        async confirmKnowledgeIngest() {
          const u = this.knowledgeUpload;
          if (!u.projectType.trim()) { u.error = "Project type is required"; return; }
          u.error = null;
          try {
            const resp = await fetchApi("/api/genesis/knowledge/ingest", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                upload_id: u.uploadId,
                project_type: u.projectType.trim(),
                domain: u.domain.trim() || "auto",
                purpose: u.purpose.trim() || null,
                context: u.context.trim() || "",
                mode: u.mode || "extract",
              }),
            });
            if (!resp.ok) {
              const err = await resp.json().catch(() => ({}));
              throw new Error(err.error || "Ingest failed");
            }
            this._resetKnowledgeUpload();
            await this.fetchKnowledgeUploads();
            this._startUploadPolling();
          } catch (e) {
            u.error = e.message;
          }
        },
        _resetKnowledgeUpload() {
          this.knowledgeUpload = {
            dragging: false, file: null, uploading: false, confirm: false,
            uploadId: null, projectType: "", domain: "", purpose: "", context: "", mode: "extract", error: null,
          };
        },
        async cancelKnowledgeUpload() {
          const uploadId = this.knowledgeUpload.uploadId;
          // Clean up server-side file + DB record. fetchApi returns non-2xx
          // responses instead of throwing, so a refusal has to be read off the
          // response; the dialog stays open and shows it. 404 means the upload
          // is already gone, which is what Cancel wants.
          if (uploadId) {
            try {
              const resp = await fetchApi(`/api/genesis/knowledge/upload/${uploadId}`, { method: "DELETE" });
              if (!resp.ok && resp.status !== 404) {
                const err = await resp.json().catch(() => ({}));
                throw new Error(err.error || `Cancel failed (${resp.status})`);
              }
            } catch (e) {
              this.knowledgeUpload.error = e.message;
              return;
            }
          }
          this._resetKnowledgeUpload();
        },
        async fetchKnowledgeUploads() {
          try {
            const resp = await fetchApi("/api/genesis/knowledge/uploads");
            if (resp && resp.ok) {
              const data = await resp.json();
              this.knowledgeUploads = data.uploads || [];
            }
          } catch (e) { console.warn("Uploads list failed:", e); }
        },
        _startUploadPolling() {
          if (this._uploadPollInterval) return;
          this._uploadPollInterval = setInterval(async () => {
            await this.fetchKnowledgeUploads();
            const hasActive = this.knowledgeUploads.some(u => u.status === "processing");
            if (!hasActive) {
              clearInterval(this._uploadPollInterval);
              this._uploadPollInterval = null;
              // Refresh knowledge data since new units may have been created
              await this.fetchKnowledgeRecent();
              await this.fetchKnowledgeStats();
            }
          }, 3000);
        },
        _formatFileSize(bytes) {
          if (!bytes) return "—";
          if (bytes < 1024) return bytes + " B";
          if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
          return (bytes / (1024 * 1024)).toFixed(1) + " MB";
        },

        // ── Confirm modal ─────────────────────────────────────
        showConfirm(title, message) {
          return new Promise(resolve => {
            this.confirmModal = { show: true, title, message, _resolve: resolve };
          });
        },
        _confirmModalResolve(result) {
          if (this.confirmModal._resolve) this.confirmModal._resolve(result);
          this.confirmModal = { show: false, title: '', message: '', _resolve: null };
        },

        // ── Backup tab fetches ───────────────────────────────────
        async fetchBackupStatus() {
          try {
            const resp = await fetchApi("/api/genesis/backup/status");
            if (resp && resp.ok) { this.backupStatus = await resp.json(); }
          } catch (e) { console.warn("Backup status failed:", e); }
        },
        // Human labels for the interval preset keys the API speaks.
        _intervalLabels: { '3h': 'every 3 hours', '6h': 'every 6 hours',
          '12h': 'every 12 hours', daily: 'daily' },
        // Headline health: is the backup system OK, at-risk, or failing?
        backupHeadline() {
          const bs = this.backupStatus;
          const lb = bs && bs.last_backup;
          const sch = bs && bs.schedule;
          const enabled = sch && sch.enabled;
          const active = sch && sch.active;
          if (!lb) return { text: 'No backups yet', color: '#ffb74d' };
          if (!lb.success) return { text: 'Failing', color: '#ef9a9a' };
          if (!enabled) return { text: 'On demand only (not scheduled)', color: '#ffb74d' };
          // enabled but not loaded/running (e.g. stopped out-of-band, or failed to
          // start) — the timer won't fire, so "Active" would misreport. Say so.
          if (!active) return { text: 'Scheduled, but the timer is not running', color: '#ffb74d' };
          return { text: 'Active', color: '#81c784' };
        },
        // Page-top banner: render the server-computed backup_health verdict. ALL
        // health logic (precedence, staleness math, tier/backend resolution) lives
        // server-side in routes/backup.py::_backup_health — the client only maps
        // state → colour. Returns a styled {text,color,bg,border} for a warn/critical
        // state, or null when healthy or backupStatus has not loaded yet.
        backupBanner() {
          const bh = this.backupStatus && this.backupStatus.backup_health;
          if (!bh || bh.state === 'ok') return null;
          const s = bh.state === 'critical'
            ? { color: '#d9534f', bg: 'rgba(217,83,79,0.15)', border: '#d9534f' }
            : { color: '#f0ad4e', bg: 'rgba(240,173,78,0.15)', border: '#f0ad4e' };
          return { ...s, text: bh.reason };
        },
        // "every 6 hours · last 12:10 PM ✓ · next 6:10 PM" — the at-a-glance line.
        backupScheduleLine() {
          const bs = this.backupStatus;
          const sch = bs && bs.schedule;
          const lb = bs && bs.last_backup;
          const parts = [];
          if (sch && sch.enabled) {
            const key = sch.interval;
            if (key && key !== 'custom' && this._intervalLabels[key]) parts.push(this._intervalLabels[key]);
            else if (key === 'custom') parts.push('custom schedule');
            else parts.push('scheduled');
          } else {
            parts.push('not scheduled');
          }
          if (lb && lb.timestamp) {
            const when = new Date(lb.timestamp).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
            parts.push('last ' + when + (lb.success ? ' ✓' : ' ✗'));
          }
          if (sch && sch.enabled && sch.next_run) parts.push('next ' + sch.next_run);
          return parts.join(' · ');
        },
        // Off-site (Tier-2) health label + colour from the status/backend fields.
        tier2Health() {
          const t2 = this.backupStatus && this.backupStatus.destinations
            && this.backupStatus.destinations.tier2;
          if (!t2 || t2.backend === 'none' || !t2.backend)
            return { text: 'Not configured', color: 'var(--color-text-secondary)' };
          const s = t2.status;
          if (s === 'ok') return { text: 'Off-site copy confirmed', color: '#81c784' };
          if (s === 'partial') return { text: 'Partial — last off-site copy incomplete', color: '#ffb74d' };
          if (s === 'no_smbclient') return { text: 'smbclient not installed', color: '#ef9a9a' };
          if (s === 'not_configured') return { text: 'Not configured', color: 'var(--color-text-secondary)' };
          return { text: s || 'unknown', color: '#ffb74d' };
        },
        async triggerBackup() {
          try {
            const resp = await fetchApi("/api/genesis/backup/trigger", { method: "POST" });
            // Type=oneshot backup runs ~5 min; status won't reflect it immediately.
            if (resp && resp.ok) { alert("Backup started — a full run takes a few minutes. If memory is short it first waits for it, up to an hour; the log shows progress."); setTimeout(() => this.fetchBackupStatus(), 8000); }
            else { alert("Trigger failed"); }
          } catch (e) { alert("Trigger failed: " + e.message); }
        },
        async fetchBackupConfig() {
          try {
            const resp = await fetchApi("/api/genesis/backup/config");
            if (resp && resp.ok) {
              const c = await resp.json();
              this.backupConfig = c;
              const f = this.backupConfigForm;
              f.repo = c.repo || '';
              f.tier2_backend = c.tier2_backend || 'none';
              f.local_path = c.local_path || '';
              f.nas = c.nas || '';
              f.nas_user = c.nas_user || '';
              // A "custom"/null server interval can't be a preset dropdown value;
              // default the control to 6h but DON'T mark dirty, so a plain Save
              // never rewrites a hand-edited schedule (scheduleDirty gates it).
              f.schedule_interval = (c.schedule_interval && c.schedule_interval !== 'custom')
                ? c.schedule_interval : '6h';
              f.schedule_enabled = c.schedule_enabled !== false;
              this.scheduleDirty = false;   // loaded state is not a user change
              // passphrase / nas_pass are write-only — never populated.
            }
          } catch (e) { console.warn("Backup config fetch failed:", e); }
        },
        async saveBackupConfig() {
          this.backupConfigSaving = true;
          this.backupConfigMsg = null;
          try {
            const f = this.backupConfigForm;
            const body = {};
            // Only send the backend when the user actually changed it — the
            // loaded value may be a backward-compat resolution (NAS-only → smb);
            // re-sending it unchanged would gratuitously pin an explicit selector.
            if (f.tier2_backend !== (this.backupConfig?.tier2_backend || 'none')) {
              body.tier2_backend = f.tier2_backend;
            }
            // The schedule is a stateful side-effect — only touch it when the
            // user actually changed the schedule controls.
            if (this.scheduleDirty) {
              body.schedule_interval = f.schedule_interval;
              body.schedule_enabled = f.schedule_enabled;
            }
            // Only send repo if the user actually changed it — re-sending the
            // credential-stripped value would clobber any token in the stored URL.
            if (f.repo && f.repo !== (this.backupConfig?.repo || '')) body.repo = f.repo;
            if (f.local_path) body.local_path = f.local_path;
            if (f.nas) body.nas = f.nas;
            if (f.nas_user) body.nas_user = f.nas_user;
            if (f.nas_pass) body.nas_pass = f.nas_pass;
            if (f.passphrase) body.passphrase = f.passphrase;
            const resp = await fetchApi("/api/genesis/backup/config", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body),
            });
            const data = resp ? await resp.json() : null;
            if (resp && resp.ok) {
              this.backupConfigMsg = {
                ok: true,
                text: "Saved. Schedule changes apply now; destination/credential changes apply on the next run.",
                warnings: (data && data.warnings) || [],
              };
              f.nas_pass = ''; f.passphrase = '';   // clear write-only fields
              this.scheduleDirty = false;
              this.fetchBackupConfig();
              this.fetchBackupStatus();
            } else {
              const detail = data && (data.error +
                (data.details ? ': ' + data.details.join('; ') : ''));
              this.backupConfigMsg = { ok: false, text: detail || "Save failed", warnings: [] };
            }
          } catch (e) {
            this.backupConfigMsg = { ok: false, text: String(e), warnings: [] };
          } finally {
            this.backupConfigSaving = false;
          }
        },

        // ── Update methods ──────────────────────────────────────
        async fetchUpdateStatus() {
          try {
            const resp = await fetchApi("/api/genesis/updates/status");
            if (resp && resp.ok) { this.updateStatus = await resp.json(); }
          } catch (e) { console.warn("Update status failed:", e); }
        },
        async checkForUpdates() {
          this._checkingForUpdates = true;
          this._checkUpToDate = false;
          try {
            const resp = await fetchApi("/api/genesis/updates/check", { method: "POST" });
            if (resp && resp.ok) {
              const check = await resp.json();
              if (!this.updateStatus) await this.fetchUpdateStatus();
              if (check.commits_behind > 0) {
                this.updateStatus.update_available = {
                  commits_behind: check.commits_behind,
                  target_tag: check.target_tag,
                  summary: check.summary,
                  detected_at: new Date().toISOString(),
                };
              } else {
                this.updateStatus.update_available = null;
                this._checkUpToDate = true;
                setTimeout(() => { this._checkUpToDate = false; }, 4000);
              }
            } else {
              let msg = "Could not reach upstream";
              try { const body = await resp.json(); if (body.error) msg = body.error; } catch {}
              alert("Check failed: " + msg);
            }
          } catch (e) { alert("Server unreachable — is Genesis running?"); }
          this._checkingForUpdates = false;
          this.fetchDeployedState();  // the check fetched origin/main
        },
        async fetchDeployedState() {
          const seq = ++this._deployedSeq;
          let next;
          try {
            const resp = await fetchApi("/api/genesis/deployed-state");
            // A failed read replaces the last reading: an old one would still show green.
            next = resp && resp.ok ? await resp.json() : { error: "the server did not answer" };
          } catch (e) {
            console.warn("Deployed state failed:", e);
            next = { error: "the server could not be reached" };
          }
          // Judged after the body is parsed: only a reply newer than the last one
          // applied (success or error) replaces it.
          if (seq <= this._deployedApplied) return;
          this._deployedApplied = seq;
          this.deployedState = next;
        },
        // The reading's own time ("as of 14:05"), from read_at: the page shows
        // how old a reading is and computes nothing else from it.
        deployedAsOf() {
          const d = this.deployedState;
          const at = d && d.read_at ? new Date(d.read_at) : null;
          if (!at || isNaN(at.getTime())) return "";
          // The server's fixed words when the reading was not checked for
          // changes, or changed while it was read.
          const check = d.facts && d.facts.reading && d.facts.reading.words;
          const when = "as of " + at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
          return check ? when + " (" + check + ")" : when;
        },
        // The server's facts block, the same in the full reading and the
        // counts-only summary: every count and its words are computed there once,
        // and the page only shows them.
        deployedFacts() {
          const d = this.deployedState;
          if (!d || d.error || !d.facts) return null;
          return { ...d.facts, verdict: d.verdict || {}, hidden: !!d.detail_hidden };
        },
        // The one formatter: a row's words as the server wrote them, "?" without them.
        deployedWords(key) {
          const f = this.deployedFacts();
          const fact = f ? f[key] : null;
          return fact && fact.words != null ? fact.words : "?";
        },
        // Why a row is unknown (full reading only; the summary carries no reasons).
        deployedReason(key) {
          const f = this.deployedFacts();
          const fact = f ? f[key] : null;
          return (fact && fact.reason) || "";
        },
        // A row's mark from the server's verdict (ok / attention / unknown): the
        // page decides no green itself.
        deployedMark(row) {
          const f = this.deployedFacts();
          const v = f ? f.verdict[row] : null;
          if (v === "ok") return { text: "✔", style: "color:#4caf50" };
          if (v === "attention") return { text: "●", style: "color:#f0ad4e" };
          return { text: "?", style: "color:var(--color-text-secondary)" };
        },
        // One line for the overview; null until a reading arrives.
        deployedLine() {
          const f = this.deployedFacts();
          if (!f) return this.deployedState && this.deployedState.error ? "Deployed state: could not be read" : null;
          return f.line || null;
        },
        deployedAllGreen() {
          const f = this.deployedFacts();
          const rows = ["server", "not_on_main", "behind", "live", "dirty", "host_guardian"];
          return !!f && rows.every((r) => f.verdict[r] === "ok");
        },
        async fetchUpdateProgress() {
          try {
            const resp = await fetchApi("/api/genesis/updates/progress");
            if (resp && resp.ok) { this.updateProgress = await resp.json(); }
          } catch (e) { /* server may be down during update */ }
        },
        _updatePhaseLabel(phase) {
          const labels = {
            fetching: "Fetching latest code...",
            merging: "Merging updates...",
            bootstrap: "Running bootstrap...",
            migrations: "Running migrations...",
            health_check: "Verifying system health...",
            done: "Update complete",
          };
          return labels[phase] || "Starting update...";
        },
        async applyUpdate() {
          const msg = "Apply Genesis update?\n\nA background session will:\n\u2022 Back up data\n\u2022 Merge latest code\n\u2022 Resolve trivial conflicts automatically\n\u2022 Run migrations & restart services\n\u2022 Verify health\n\nContinue?";
          if (!(await this.showConfirm("Apply Update", msg))) return;
          this._updating = true;
          try {
            const resp = await fetchApi("/api/genesis/updates/apply", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ supervised: true }),
            });
            // A refusal (nothing started) is shown, as resolveConflicts does; the
            // poll below would otherwise end quietly as if the update had run.
            if (resp && !resp.ok) {
              let data = {};
              try { data = await resp.json(); } catch (e) { /* not JSON */ }
              alert("Failed: " + (data.error || "HTTP " + resp.status));
              this._updating = false;
                this.fetchDeployedState();
              return;
            }
          } catch (e) { /* expected — server may restart */ }
          const start = Date.now();
          let seenInProgress = false;
          const poll = setInterval(async () => {
            try {
              await this.fetchUpdateProgress();
              const prog = this.updateProgress;
              if (!prog) return;
              if (prog.in_progress) seenInProgress = true;
              // Conflicts detected — stop polling, show resolve UI
              if (prog.escalation && (prog.escalation.includes("tier3_needed") || prog.escalation.includes("tier2_needed"))
                  && !prog.in_progress) {
                clearInterval(poll);
                this._updating = false;
                this.fetchDeployedState();
                await this.fetchUpdateStatus();
                return;
              }
              // Failed state (not success, not in progress)
              if (prog.failed && !prog.in_progress) {
                clearInterval(poll);
                this._updating = false;
                this.fetchDeployedState();
                await this.fetchUpdateStatus();
                return;
              }
              // Success
              if (!prog.in_progress && prog.summary && prog.summary.startsWith("success")) {
                clearInterval(poll);
                this._updating = false;
                this.fetchDeployedState();
                await this.fetchUpdateStatus();
                await this.fetchHealth();
                return;
              }
              // Fallback: health ok + not in progress
              if (!prog.in_progress) {
                const resp = await fetchApi("/api/genesis/health");
                if (resp && resp.ok) {
                  clearInterval(poll);
                  this._updating = false;
                this.fetchDeployedState();
                  await this.fetchUpdateStatus();
                  await this.fetchHealth();
                  return;
                }
              }
              // Silent-death detection: process ended without leaving any state
              if (!prog.in_progress && !prog.summary && !prog.escalation && !(prog.conflicts && prog.conflicts.length)) {
                if (seenInProgress || Date.now() - start > 30000) {
                  clearInterval(poll);
                  this._updating = false;
                this.fetchDeployedState();
                  alert("Update process ended without completing.\nCheck server logs for status.");
                  await this.fetchUpdateStatus();
                  return;
                }
              }
            } catch (e) { /* server may be restarting, keep polling */ }
            // Backstop: if server is completely dead, stop after 30 min
            if (Date.now() - start > 1800000) {
              clearInterval(poll);
              this._updating = false;
              alert("Update polling timed out after 30 minutes.\nCheck server status manually.");
              return;
            }
          }, 5000);
        },
        async resolveConflicts() {
          if (!(await this.showConfirm("Resolve Conflicts", "Spawn an Opus session to resolve deep merge conflicts?\n\nThis may take a few minutes."))) return;
          this._resolvingConflicts = true;
          try {
            const resp = await fetchApi("/api/genesis/updates/resolve", { method: "POST" });
            if (resp && !resp.ok) {
              const data = await resp.json();
              alert("Failed: " + (data.error || "unknown error"));
              this._resolvingConflicts = false;
              return;
            }
          } catch (e) { /* server may restart */ }
          // Poll for completion
          const poll = setInterval(async () => {
            try {
              await this.fetchUpdateProgress();
              if (this.updateProgress && !this.updateProgress.in_progress) {
                clearInterval(poll);
                this._resolvingConflicts = false;
                await this.fetchUpdateStatus();
                await this.fetchHealth();
              }
            } catch (e) { /* keep polling */ }
          }, 5000);
          // Safety timeout — alert and refresh status so user isn't left with a blank UI
          setTimeout(async () => {
            clearInterval(poll);
            this._resolvingConflicts = false;
            alert("Conflict resolution did not complete after 15 minutes.\nCheck server logs for status.");
            await this.fetchUpdateStatus();
          }, 900000);
        },

        async dismissUpdate() {
          // A record that still guards (unactivated code, a half-written
          // checkout, or a record that cannot be read): dismissing it lets
          // code-only deploys and the live engine restart onto the checkout.
          if (this.updateProgress?.guards && !(await this.showConfirm("Dismiss update record",
            "An earlier update has not finished: it merged code it has not activated, left the checkout half-written (on live, scripts/deploy_candidates repair-move puts that back; Dismiss does not), or its record cannot be read.\n\nDismissing it lets code-only deploys restart onto the checkout as it stands. Dismiss anyway?"))) return;
          try {
            await fetchApi("/api/genesis/updates/dismiss", { method: "POST" });
            this.updateProgress = {};
            await this.fetchUpdateStatus();
          } catch (e) { console.warn("Dismiss failed:", e); }
        },

        // ── Settings hub fetches ─────────────────────────────────
        async fetchSettingsDomains() {
          try {
            const resp = await fetchApi("/api/genesis/settings");
            if (resp && resp.ok) { this.settingsDomains = await resp.json(); }
          } catch (e) { console.warn("Settings index failed:", e); }
          // Also fetch the current timezone + the dropdown option list.
          try {
            const tzResp = await fetchApi("/api/genesis/settings/timezone");
            if (tzResp && tzResp.ok) {
              const d = await tzResp.json();
              this.systemTimezone = d.timezone;
              this.timezoneOptions = Array.isArray(d.options) ? d.options : [];
            }
          } catch (e) { /* ignore */ }
        },
        async saveTimezone(tz) {
          // Write the chosen zone to genesis.yaml (the authoritative source) via
          // the settings/timezone endpoint. Display updates immediately; scheduled
          // jobs re-time on the next restart (hence the restart prompt).
          if (!tz || tz === this.systemTimezone) { return; }
          this.timezoneSaving = true;
          try {
            const resp = await fetchApi("/api/genesis/settings/timezone", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ timezone: tz }),
            });
            if (resp && resp.ok) {
              const d = await resp.json();
              this.systemTimezone = d.timezone || tz;
              // A `warning` means the config file was malformed and has been REPLACED
              // with a timezone-only file, with the original copied aside. Say so
              // instead of the routine success line: the operator's network, GitHub
              // and custom settings are no longer active, and the backup path is the
              // only way back. Surfacing it in the restart banner is not enough on its
              // own — an alert makes it impossible to miss, because the cost of
              // missing it is silently running without the settings you configured.
              if (d.warning) {
                this.settingsRestartMessage = "\u26a0 " + d.warning;
                alert(d.warning);
              } else {
                this.settingsRestartMessage =
                  "Timezone set to " + this.systemTimezone +
                  " — display updates now; most scheduled jobs re-time after a Genesis restart.";
              }
            } else {
              const err = resp ? await resp.json().catch(() => ({})) : {};
              alert("Timezone update failed: " + (err.error || "Unknown error"));
            }
          } catch (e) {
            console.warn("saveTimezone failed:", e);
            alert("Timezone update failed: network error");
          } finally {
            this.timezoneSaving = false;
          }
        },
        async fetchSettingsData(domain) {
          try {
            const resp = await fetchApi(`/api/genesis/settings/${domain}`);
            if (resp && resp.ok) {
              const d = await resp.json();
              this.settingsData[domain] = d.config;
              // What the editor showed, sent back on save so the server can
              // tell a change the user made from a value merely shown.
              this.settingsShown[domain] = JSON.parse(JSON.stringify(d.config));
            }
          } catch (e) { console.warn(`Settings fetch ${domain} failed:`, e); }
        },
        async saveSettings(domain, confirmGateDisable = false) {
          this.settingsSaving = true;
          try {
            const payload = { ...this.settingsData[domain] };
            // The server writes only the keys changed from what the form showed
            // (_CHANGED_KEYS_ONLY), so a save turns the setting on exactly when it
            // is on here and was not on in the form as loaded. Ask then.
            // As the server judges it: enabled exactly true (absent means true).
            const fvsOn = c => !!c && c.mode === "on" && (c.enabled === true || c.enabled === undefined);
            if (domain === "file_viewer_secrets" && fvsOn(payload) && !fvsOn(this.settingsShown[domain])
                && !(await this.showConfirm("Show secrets.env in Files", this._FILE_VIEWER_SECRETS_CONFIRM))) {
              this.settingsSaving = false;
              return;
            }
            if (confirmGateDisable) { payload.confirm_disable_approval_gate = true; }
            if (this.settingsShown[domain]) { payload.__shown = this.settingsShown[domain]; }
            const resp = await fetchApi(`/api/genesis/settings/${domain}`, {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload),
            });
            if (resp && resp.status === 409 && !confirmGateDisable) {
              // Protected key: disabling the mandatory approval gate needs an
              // explicit human confirmation, then a single retry with the flag.
              const err = await resp.json().catch(() => ({}));
              this.settingsSaving = false;
              const detail = typeof err.details === "string" ? err.details : "This disables the mandatory approval gate for ALL autonomous sessions.";
              if (window.confirm(detail + "\n\nProceed?")) {
                return this.saveSettings(domain, true);
              }
              return;
            }
            if (resp && resp.ok) {
              const d = await resp.json();
              this.settingsData[domain] = d.config;
              this.settingsShown[domain] = JSON.parse(JSON.stringify(d.config));
              this.settingsEditing = null;
              if (domain === "autonomous_cli_policy") {
                this.fetchAutonomousCliPolicy();
              }
              if (d.needs_restart) { this.settingsRestartMessage = "Settings saved. Restart Genesis server to apply."; }
            } else {
              const err = await resp.json().catch(() => ({}));
              const detail = Array.isArray(err.details) ? err.details.join(", ") : (err.details || err.error || "Unknown error");
              alert("Save failed: " + detail);
            }
          } catch (e) { alert("Save failed: " + e.message); }
          this.settingsSaving = false;
        },
        startEditSettings(domain) {
          if (!this.settingsData[domain]) { this.fetchSettingsData(domain); }
          this.settingsEditing = domain;
        },
        viewSettings(domain) {
          if (this.settingsViewing === domain) { this.settingsViewing = null; return; }
          if (!this.settingsData[domain]) { this.fetchSettingsData(domain); }
          this.settingsViewing = domain;
        },

        // ── Provider Keys methods ────────────────────────────────
        async fetchSecrets() {
          try {
            const resp = await fetchApi("/api/genesis/secrets");
            if (resp && resp.ok) {
              const body = await resp.json();
              this.secretsGroups = body.groups;
              // Without this the editor cannot tell "not set" from "set but not
              // readable by you" — the whole reason the server sends it.
              const wasWithheld = this.secretsWithheld;
              this.secretsWithheld = !!body.values_withheld;
              // A SEED taken under the old disclosure state is stale the moment
              // that state flips. Open a field while values are withheld, log
              // in elsewhere, let a refresh land, then Save without typing: the
              // untouched-and-withheld refusal no longer applies, and the empty
              // seed reaches the clear path for an override the operator never
              // saw.
              //
              // Drop the stale SEEDS — but NOT a value the operator TYPED.
              // Wiping every buffer here discards unsaved work: setting a
              // password in one field triggers this refresh and would erase a
              // key half-entered in another, silently. A typed value is input,
              // not a stale seed. Untouched fields are closed instead, so they
              // re-seed correctly under the new state when re-opened.
              if (wasWithheld !== this.secretsWithheld) {
                const editing = {}, values = {}, seeded = {};
                for (const k of Object.keys(this.secretsValues)) {
                  const touched = (this.secretsValues[k] || '')
                    !== (this.secretsSeeded[k] || '');
                  if (touched) {
                    editing[k] = true;
                    values[k] = this.secretsValues[k];
                    // KEEP the seed for a field we are keeping open. An earlier
                    // version cleared the whole map here, reasoning that every
                    // seed is stale — true except for the one value the feature
                    // is about. With the seed gone, `untouched` on the save path
                    // degenerates to `val === ''`, so an operator who DELIBERATELY
                    // emptied a field they could read gets the withheld-refusal
                    // instead of their clear, with a message that is false for
                    // that field (it did not open empty). The seed of a RETAINED
                    // field is not stale in the sense that matters: it is the
                    // record of what the operator started from, which is exactly
                    // what distinguishes a typed clear from an empty seed.
                    seeded[k] = this.secretsSeeded[k];
                  }
                }
                // Dropped fields lose their seeds, which was the point.
                this.secretsSeeded = seeded;
                this.secretsEditing = editing;
                this.secretsValues = values;
                // A refusal banner raised under the OLD state is wrong under the
                // new one — it tells an operator who has just logged in to log in.
                if (this.secretsMessage && this.secretsMessage.type === 'error') {
                  this.secretsMessage = null;
                }
              }
            }
          } catch (e) { console.warn("Secrets fetch failed:", e); }
        },
        toggleSecretEdit(keyName) {
          const opening = !this.secretsEditing[keyName];
          this.secretsEditing = {...this.secretsEditing, [keyName]: opening};
          if (!opening) {
            delete this.secretsValues[keyName];
            delete this.secretsSeeded[keyName];
            return;
          }
          // SEED the buffer from the current value. Without this it stays undefined
          // until an `input` event, so opening a configured override and pressing
          // Save WITHOUT TYPING reads as empty — and since empty now means "unset",
          // that silently deleted the override. An untouched field must mean "no
          // change", never "delete".
          const def = (this.secretsGroups || []).flatMap(g => g.keys || [])
            .find(k => k.key === keyName);
          const seed = (def && def.value) || '';
          this.secretsValues = {...this.secretsValues, [keyName]: seed};
          this.secretsSeeded = {...this.secretsSeeded, [keyName]: seed};
        },
        async saveSecret(keyName) {
          const val = (this.secretsValues[keyName] || '').trim();
          // SAVE NEVER CLEARS. Clearing is its own button and its own request
          // (clearSecret, which sends an explicit null), so an empty field is
          // never read as destructive intent by anything — not this handler, not
          // the server, which answers 422 for an empty value. That is what makes
          // the untouched-field hazard impossible rather than merely guarded:
          // the old code had to INFER whether a blank box meant "unchanged" or
          // "delete it", and no client could tell those apart.
          //
          // A WITHHELD value seeds the buffer EMPTY because the server sent no
          // value to seed it with, not because the override is unset. Checked
          // FIRST so such a field gets the message explaining WHY it looks
          // empty, instead of the generic one below.
          //
          // INERT TODAY, and kept deliberately: `secretsWithheld` is
          // `!!body.values_withheld` and the server sends no such field yet, so
          // this branch cannot fire at runtime. It is the client half of a
          // two-PR contract and lands with its server half; deleting it now
          // would only mean re-adding it there. When that lands it gives the
          // operator a message the generic refusal below cannot — WHY the field
          // looks empty — rather than any additional protection.
          const untouched = val === (this.secretsSeeded[keyName] || '').trim();
          if (!val && this.secretsWithheld && untouched) {
            this.secretsMessage = {type: 'error', text:
              'Values are hidden until you log in, so this field opened empty ' +
              'whether or not ' + keyName + ' is set. Nothing was saved. Type a ' +
              'new value to replace it, or log in to see and clear the current one.'};
            return;
          }
          if (!val) {
            this.secretsMessage = {type: 'error', text:
              'Value cannot be empty. Use Clear to remove an override.'};
            return;
          }
          this.secretsSaving = true;
          try {
            const resp = await fetchApi("/api/genesis/secrets", {
              method: "PUT", headers: {"Content-Type": "application/json"},
              body: JSON.stringify({keys: {[keyName]: val}}),
            });
            const d = await resp.json();
            if (resp.ok) {
              // Setting DASHBOARD_PASSWORD here activates the /api mutation gate
              // immediately; authenticate the session so this editor path (an
              // advertised password-setup route) doesn't 401 the user's next action.
              if (keyName === 'DASHBOARD_PASSWORD') { await this._establishSession(val); }
              this.secretsEditing = {...this.secretsEditing, [keyName]: false};
              delete this.secretsValues[keyName];
              delete this.secretsSeeded[keyName];
              this.secretsMessage = {type: 'restart', text: `${keyName} saved. Changes take effect after server restart.`};
              this.fetchSecrets();
              // Keep the readiness panel + password nudge in sync: a provider key
              // (incl. DASHBOARD_PASSWORD) just changed the setup-status signals.
              this.loadSetupStatus();
            } else {
              this.secretsMessage = {type: 'error', text: d.error || 'Save failed'};
            }
          } catch (e) { this.secretsMessage = {type: 'error', text: e.message}; }
          this.secretsSaving = false;
        },
        async clearSecret(keyName) {
          // Clearing is a GESTURE of its own, never an inference from an empty
          // field: an explicit button sending an explicit `null`. On the wire
          // `null` means clear, `""` is refused as ambiguous, and omitting the
          // key means no change — so this request cannot be confused with a save
          // that happened to have nothing typed in it.
          //
          // Deliberately NOT carrying saveSecret's `_establishSession` branch:
          // that exists because SETTING DASHBOARD_PASSWORD arms the mutation gate
          // mid-flight, and DASHBOARD_PASSWORD is not clearable (it ships
          // uncommented, so it is not an optional override and the server 422s a
          // null for it). Copying that branch here would mint a session on a clear.
          if (!confirm(
                'Remove the ' + keyName + ' override?\n\nThe setting falls back to ' +
                'genesis.yaml or its built-in default.')) {
            return;
          }
          this.secretsSaving = true;
          try {
            const resp = await fetchApi("/api/genesis/secrets", {
              method: "PUT", headers: {"Content-Type": "application/json"},
              body: JSON.stringify({keys: {[keyName]: null}}),
            });
            const d = await resp.json();
            if (resp.ok) {
              this.secretsEditing = {...this.secretsEditing, [keyName]: false};
              delete this.secretsValues[keyName];
              delete this.secretsSeeded[keyName];
              // READ the echo rather than assume. This is the only site that can
              // send a null, so it is the only place the clear half of the
              // contract can be checked at all: if a future server stops
              // reporting the key as cleared — a renamed field, a changed
              // contract — the operator must not be told it worked. An absent
              // field and an absent key both degrade to a caveat, never to a
              // false success and never to a blocked request.
              const confirmedCleared = Array.isArray(d.cleared) && d.cleared.includes(keyName);
              this.secretsMessage = confirmedCleared
                ? {type: 'restart', text: `${keyName} cleared. Changes take effect after server restart.`}
                : {type: 'error', text: `${keyName}: the server accepted the request but did not report it as cleared. Check its status before assuming the override is gone.`};
              // The same two refreshes the save path does. Without them the row
              // keeps reading `configured` after a successful clear, and the
              // readiness panel keeps counting a key that is gone.
              this.fetchSecrets();
              this.loadSetupStatus();
            } else {
              this.secretsMessage = {type: 'error', text: d.error || 'Clear failed'};
            }
          } catch (e) { this.secretsMessage = {type: 'error', text: e.message}; }
          this.secretsSaving = false;
        },

        // ── First-run onboarding wizard methods ──────────────────
        async loadSetupStatus() {
          try {
            const resp = await fetchApi("/api/genesis/setup-status");
            if (resp && resp.ok) {
              this.setupStatus = await resp.json();
              this.setupStatusStale = false;
              // Smart default for the persistent readiness panel: expanded while there is
              // still headroom to configure (tier < 3), auto-collapsed once fully Autonomous.
              // Only until the user manually toggles it — then their choice is respected.
              if (!this.readinessPanelTouched) {
                this.readinessPanelOpen = (this.setupStatus?.tier ?? 0) < 3;
              }
            } else if (this.setupStatus) {
              // A failed refresh must not keep presenting the previous snapshot as current
              // (the panel now deliberately re-refreshes on return to Overview).
              this.setupStatusStale = true;
            }
          } catch (e) {
            if (this.setupStatus) { this.setupStatusStale = true; }
          }
        },
        toggleReadinessPanel() {
          this.readinessPanelTouched = true;
          this.readinessPanelOpen = !this.readinessPanelOpen;
        },
        openReadinessPanel() {
          // Header-nudge target: jump to Overview, force the panel open, scroll to it.
          this.readinessPanelTouched = true;
          this.readinessPanelOpen = true;
          this.navigateTo("overview", "readiness-panel");
        },
        get readinessNextStep() {
          // The single "what unlocks next" line, derived from the cumulative tier.
          // Config-framed (never implies live behavior); null-safe before setupStatus loads.
          const s = this.setupStatus;
          if (!s) return { reached: false, text: "" };
          const tier = s.tier ?? 0;
          if (tier <= 0) {
            // Name only the floor legs actually missing (all three booleans are in the payload).
            const missing = [];
            if (s.cc_oauth !== true) missing.push("Claude Code login");
            if (s.llm_key_present !== true) missing.push("a chat-model key");
            if (s.embedding_key_present !== true) missing.push("an embedding key");
            const need = missing.length ? missing.join(", ") : "the functional floor";
            return { reached: false, text: `Next: T1 Functional — add ${need}.` };
          }
          // The payload exposes Telegram reach as a single combined bool, so which of the
          // token / allowed-user-id is missing isn't knowable — use generic wording.
          if (tier === 1) return { reached: false, text: "Next: T2 Connected — finish Telegram configuration (a bot token + an allowed user id) so Genesis can reach you." };
          if (tier === 2) {
            // T3 needs BOTH ego_enabled AND onboarded; name only the prerequisite(s)
            // actually missing (an install can have the ego loop on but no marker).
            const egoOn = s.ego_enabled === true;
            const onboarded = s.onboarded === true;
            if (egoOn && !onboarded) return { reached: false, text: "Next: T3 Autonomous — complete bootstrap (the ego loop is on, but the setup-complete marker is missing)." };
            if (!egoOn && onboarded) return { reached: false, text: "Next: T3 Autonomous — enable the ego / awareness loop." };
            return { reached: false, text: "Next: T3 Autonomous — enable the ego / awareness loop and complete bootstrap." };
          }
          // Do NOT assert the approval gate here: the panel cannot see its effective
          // state, and the shipped autonomous_cli_policy default is auto-approve.
          // Config-framed ("configured on"), not a liveness claim: ego.enabled is
          // persisted YAML that only takes effect on the next server restart.
          return { reached: true, text: "Fully Autonomous — the ego / awareness loop is configured on." };
        },
        get showSetupCard() {
          const s = this.setupStatus;
          // Show while the install is not FUNCTIONAL (live floor unmet) and the user
          // has not dismissed it this session. A functional box never sees it. The
          // `setupStep>1` clause keeps the card visible once the user has started
          // stepping through it, so it doesn't vanish mid-flow if the floor flips
          // to met after they save the last key (they still see the Done summary).
          return !!s && (!s.floor_met || this.setupStep > 1) && !this.setupCardDismissed;
        },
        get setupProvider() { return this.setupProviders[this.setupProviderIdx] || this.setupProviders[0]; },
        dismissSetupCard() { this.setupCardDismissed = true; },
        async _establishSession(password) {
          // After DASHBOARD_PASSWORD is (re)set, os.environ updates immediately and
          // the /api mutation gate activates THIS request — log the session in with
          // the new password so the user isn't 401'd on their next action. Shared by
          // the wizard and the Provider Keys editor.
          try {
            await fetchApi("/api/genesis/auth/login", {
              method: "POST", headers: {"Content-Type": "application/json"},
              body: JSON.stringify({password}),
            });
          } catch (e) { /* non-fatal: user can log in manually */ }
        },
        async setupSavePassword() {
          const val = (this.setupPassword || "").trim();
          if (!val) { this.setupMsg = {type: "error", text: "Enter a password"}; return; }
          this.setupBusy = true; this.setupMsg = null;
          try {
            const resp = await fetchApi("/api/genesis/secrets", {
              method: "PUT", headers: {"Content-Type": "application/json"},
              body: JSON.stringify({keys: {DASHBOARD_PASSWORD: val}}),
            });
            if (resp.ok) {
              await this._establishSession(val);
              this.setupPassword = "";
              await this.loadSetupStatus();
              this.setupMsg = {type: "ok", text: "Password saved — you're logged in, and the dashboard now requires this password."};
              this.setupStep = 2;
            } else {
              const d = await resp.json().catch(() => ({}));
              this.setupMsg = {type: "error", text: d.error || "Save failed"};
            }
          } catch (e) { this.setupMsg = {type: "error", text: e.message}; }
          this.setupBusy = false;
        },
        async setupTestKey() {
          const key = (this.setupKeyValue || "").trim();
          if (!key) { this.setupMsg = {type: "error", text: "Enter a key first"}; return; }
          const prov = this.setupProvider;
          if (!prov.testable) { this.setupKeyTest = {valid: null, error: "No live test for this provider — it is validated on next restart."}; return; }
          this.setupKeyTest = "testing"; this.setupMsg = null;
          try {
            const resp = await fetchApi("/api/genesis/keys/test", {
              method: "POST", headers: {"Content-Type": "application/json"},
              body: JSON.stringify({provider_type: prov.providerType, key}),
            });
            this.setupKeyTest = await resp.json();
          } catch (e) { this.setupKeyTest = {valid: false, error: e.message}; }
        },
        async setupSaveKey() {
          const key = (this.setupKeyValue || "").trim();
          if (!key) { this.setupMsg = {type: "error", text: "Enter a key"}; return; }
          this.setupBusy = true; this.setupMsg = null;
          try {
            const resp = await fetchApi("/api/genesis/secrets", {
              method: "PUT", headers: {"Content-Type": "application/json"},
              body: JSON.stringify({keys: {[this.setupProvider.keyName]: key}}),
            });
            if (resp.ok) {
              const savedName = this.setupProvider.keyName;
              this.setupKeyValue = ""; this.setupKeyTest = null;
              await this.loadSetupStatus();
              const s = this.setupStatus || {};
              // The floor needs BOTH a chat/LLM key and an embedding key. Keep
              // collecting on step 2 until both legs are satisfied, rather than
              // advancing to identity after a single key (which left the wizard
              // unable to complete the floor in one pass). Auto-select a provider
              // of the still-missing kind so the next save is one click away.
              if (s.llm_key_present && s.embedding_key_present) {
                this.setupMsg = {type: "restart", text: `${savedName} saved — chat + embedding keys set. Active after the next server restart.`};
                await this.setupEnterIdentity();
              } else {
                const needKind = !s.llm_key_present ? "chat" : "embedding";
                const needLabel = needKind === "chat" ? "a chat / model key" : "an embedding key (DeepInfra or Qwen)";
                const idx = this.setupProviders.findIndex(p => p.kind === needKind);
                if (idx >= 0) { this.setupProviderIdx = idx; }
                this.setupMsg = {type: "ok", text: `${savedName} saved. Now add ${needLabel} to finish the floor — or Skip.`};
              }
            } else {
              const d = await resp.json().catch(() => ({}));
              this.setupMsg = {type: "error", text: d.error || "Save failed"};
            }
          } catch (e) { this.setupMsg = {type: "error", text: e.message}; }
          this.setupBusy = false;
        },
        async setupEnterIdentity() {
          this.setupStep = 3;
          if (this.setupIdentityLoaded) return;
          // Pre-fill from USER.md, falling back to its shipped .example seed.
          try {
            let resp = await fetchApi("/api/genesis/config-files/USER.md");
            let data = (resp && resp.ok) ? await resp.json() : null;
            let content = data && data.content;
            if (!content || content === "(failed to read file)") {
              resp = await fetchApi("/api/genesis/config-files/USER.md.example");
              data = (resp && resp.ok) ? await resp.json() : null;
              content = (data && data.content) || "";
              if (content === "(failed to read file)") content = "";
            }
            this.setupIdentity = content;
          } catch (e) { this.setupIdentity = ""; }
          this.setupIdentityLoaded = true;
        },
        async setupSaveIdentity() {
          this.setupBusy = true; this.setupMsg = null;
          try {
            const resp = await fetchApi("/api/genesis/config-files/USER.md", {
              method: "PUT", headers: {"Content-Type": "application/json"},
              body: JSON.stringify({content: this.setupIdentity}),
            });
            if (resp.ok) { await this.setupFinish(); }
            else {
              const d = await resp.json().catch(() => ({}));
              this.setupMsg = {type: "error", text: d.error || "Save failed"};
            }
          } catch (e) { this.setupMsg = {type: "error", text: e.message}; }
          this.setupBusy = false;
        },
        async setupFinish() {
          // The wizard does NOT write the ~/.genesis/setup-complete marker — that
          // marker means "bootstrap finished" and is owned by bootstrap.sh / the
          // terminal onboarding skill. Completion here just advances to the Done
          // step, which honestly reflects the LIVE floor (floor_met + its legs):
          // if keys / CC login are still missing it shows "almost there — still
          // needed …" rather than a false "you're all set". Re-read status first so
          // the summary reflects anything just saved.
          await this.loadSetupStatus();
          this.setupStep = 4;
        },

        // Map env var names → provider_type values from model_routing.yaml.
        // MAINTENANCE: update when adding new providers to config/model_routing.yaml.
        _KEY_TO_PROVIDER_TYPES: {
          API_KEY_GROQ: ['groq'],
          API_KEY_MISTRAL: ['mistral'],
          GOOGLE_API_KEY: ['google'],
          API_KEY_OPENROUTER: ['openrouter'],
          API_KEY_DEEPSEEK: ['deepseek'],
          API_KEY_QWEN: ['qwen'],
          API_KEY_ZENMUX: ['zenmux'],
          API_KEY_MINIMAX: ['minimax'],
          OPENAI_API_KEY: ['openai'],
          API_KEY_XAI: ['xai'],
          API_KEY_DEEPINFRA: ['deepinfra'],
          API_KEY_CEREBRAS: ['cerebras'],
          API_KEY_GITHUB: ['github'],
          API_KEY_SAMBANOVA: ['sambanova'],
        },
        secretHealthStatus(keyEntry) {
          if (keyEntry.status === 'not_set') return 'not_set';
          const provTypes = this._KEY_TO_PROVIDER_TYPES[keyEntry.key];
          if (!provTypes || !this.routingConfig) return keyEntry.status;
          const providers = this.routingConfig.providers || {};
          // Find all routing providers that match this key's provider types
          const matchedProviders = Object.keys(providers).filter(pname => {
            const prov = providers[pname];
            return provTypes.includes(prov.type);
          });
          if (matchedProviders.length === 0) return keyEntry.status;
          // HALF_OPEN counts as degraded, matching the backend's own rule
          // (observability/snapshots/call_sites.py treats OPEN *or* HALF_OPEN as
          // a degraded call site). This matters now that a probe no longer heals
          // a permanent/quota failure: such a breaker can sit HALF_OPEN
          // indefinitely on a low-traffic provider, and counting only 'open'
          // would paint the key green for a provider that never completes a
          // call — the same "degraded renders as healthy" bug this change fixes
          // one layer down.
          const verdicts = matchedProviders.map(p => this.breakerVerdict(p));
          const failing = verdicts.filter(v => v === 'failing').length;
          const unverified = verdicts.filter(v => v === 'unverified').length;
          if (failing === matchedProviders.length) return 'error';
          // Unverified still counts as degraded here: this indicator's
          // vocabulary is healthy/degraded/error only, and 'not proven healthy'
          // belongs on the cautious side of a two-way split.
          if (failing + unverified > 0) return 'degraded';
          return 'healthy';
        },
        secretStatusColor(status) {
          if (status === 'validated' || status === 'healthy') return '#4caf50';
          if (status === 'configured') return '#4caf50';
          if (status === 'degraded') return '#f0ad4e';
          if (status === 'error') return '#d9534f';
          return 'var(--color-text-secondary)';
        },

        // ── Auth methods ─────────────────────────────────────────
        async checkAuth() {
          try {
            const resp = await fetchApi("/api/genesis/auth/status");
            if (resp && resp.ok) {
              const d = await resp.json();
              this.authEnabled = d.enabled;
            }
          } catch (e) { /* auth check is best-effort */ }
        },
        async logout() {
          try {
            await fetchApi("/api/genesis/auth/logout", {
              method: "POST", credentials: "same-origin",
            });
          } catch (e) { /* ignore */ }
          window.location.href = "/genesis/login";
        },

        _SETTING_LABELS: {
          // Autonomous CLI Policy
          autonomous_cli_fallback_enabled: 'CLI Fallback Enabled',
          manual_approval_required: 'Manual Approval Required',
          approval_channel: 'Approval Channel',
          reask_interval_hours: 'Re-ask Interval (hours)',
          shared_export_enabled: 'Shared Export',
          // TTS
          provider: 'TTS Provider', voice_id: 'Voice ID', model: 'Model',
          stability: 'Stability', similarity_boost: 'Similarity Boost',
          style: 'Style Expressiveness', speed: 'Speed',
          use_speaker_boost: 'Speaker Boost', strip_markdown: 'Strip Markdown',
          max_chars: 'Max Characters', block_background_sessions: 'Block Background TTS',
          // Ego
          enabled: 'Enabled', cadence_minutes: 'Cadence (minutes)',
          activity_threshold_minutes: 'Activity Threshold (min)',
          max_interval_minutes: 'Max Interval (min)', backoff_multiplier: 'Backoff Multiplier',
          board_size: 'Board Size', batch_digest: 'Batch Digest',
          morning_report_hour: 'Morning Report Hour', morning_report_minute: 'Morning Report Minute',
          shadow_morning_report: 'Shadow Morning Report',
          consecutive_failure_limit: 'Failure Limit', failure_backoff_minutes: 'Failure Backoff (min)',
          // Inbox Monitor
          watch_path: 'Watch Path', response_dir: 'Response Dir Pattern',
          check_interval_seconds: 'Check Interval (sec)', batch_size: 'Batch Size',
          effort: 'Effort Level', model: 'Model', timeout_s: 'Timeout (sec)',
          // Outreach
          start: 'Start Time', end: 'End Time',
          default: 'Default Channel', blocker: 'Blocker Channel',
          alert: 'Alert Channel', surplus: 'Surplus Channel', digest: 'Digest Channel',
          max_daily: 'Max Daily Messages', surplus_daily: 'Surplus Daily Limit',
          trigger_time: 'Trigger Time', timeout_hours: 'Timeout (hours)',
          poll_interval_minutes: 'Poll Interval (min)',
          // Surplus
          interval_minutes: 'Dispatch Interval (min)', task_expiry_hours: 'Task Expiry (hours)',
          max_iterations_per_cycle: 'Max Iterations/Cycle',
          brainstorm_check_hours: 'Brainstorm Check (hours)',
          code_index_hours: 'Code Index (hours)',
          recon_gather_hours: 'Recon Gather (hours)', maintenance_hours: 'Maintenance (hours)',
          analytical_hours: 'Analytical (hours)', follow_up_dispatch_minutes: 'Follow-up Dispatch (min)',
          memory_extraction_hours: 'Memory Extraction (hours)',
          // Resilience
          transition_count: 'Transition Count', window_seconds: 'Window (sec)',
          stabilization_seconds: 'Stabilization (sec)',
          confirmation_probes: 'Confirmation Probes', confirmation_interval_s: 'Confirmation Interval (sec)',
          drain_pace_s: 'Drain Pace (sec)', embedding_pace_per_min: 'Embedding Pace/min',
          queue_overflow_threshold: 'Queue Overflow Threshold',
          max_sessions_per_hour: 'Max Sessions/Hour', throttle_threshold_pct: 'Throttle Threshold (%)',
          // Confidence Gates
          min_confidence: 'Min Confidence', min_separability: 'Min Separability',
          shadow_mode: 'Shadow Mode',
          // Updates
          interval_hours: 'Check Interval (hours)',
          auto_apply: 'Auto Apply', allowed_impacts: 'Allowed Impacts',
          backup_before_update: 'Backup Before Update',
          // Channels
          telegram: 'Telegram',
          default_model: 'Default Model', default_effort: 'Default Effort',
        },
        _SETTING_DESCS: {
          // Autonomous CLI Policy
          autonomous_cli_fallback_enabled: 'Allow background sessions to use Claude Code CLI when API routing fails',
          manual_approval_required: 'Require Telegram approval before dispatching background CC sessions',
          approval_channel: 'Channel for approval requests (must be configured and reachable)',
          reask_interval_hours: 'Hours between re-asking for approval on the same task',
          shared_export_enabled: 'Export policy to Guardian shared mount for host-side enforcement',
          // TTS
          provider: 'Active TTS provider. Requires restart to switch.',
          voice_id: 'Voice ID string from the TTS provider (e.g., ElevenLabs voice ID)',
          model: 'LLM model for processing (fable = most capable, opus = high quality, haiku = fastest)',
          stability: '0.0\u20131.0: higher = more consistent voice',
          similarity_boost: '0.0\u20131.0: higher = closer to original voice',
          style: '0.0\u20131.0: higher = more expressive delivery',
          speed: '0.7\u20131.2: playback speed multiplier',
          use_speaker_boost: 'Apply TTS provider speaker boost enhancement',
          strip_markdown: 'Remove markdown formatting before synthesis',
          max_chars: 'Maximum text length sent to TTS',
          block_background_sessions: 'Prevent background sessions from triggering voice',
          // Ego
          enabled: 'Enable autonomous ego sessions (proposal pipeline)',
          cadence_minutes: 'Base interval between autonomous cycles',
          activity_threshold_minutes: 'Min time since last user activity before running',
          max_interval_minutes: 'Maximum backoff cap (prevents indefinite delays)',
          backoff_multiplier: 'How much to increase interval on idle cycles',
          board_size: 'Max active proposals on the bulletin board (ego tables excess)',
          batch_digest: 'Bundle ego proposals into periodic digests instead of individual messages',
          morning_report_hour: 'Hour (0\u201323) to send the daily morning report',
          morning_report_minute: 'Minute (0\u201359) for morning report delivery',
          shadow_morning_report: 'Send reports to a test topic for validation before going live',
          consecutive_failure_limit: 'Consecutive failures before circuit breaker trips',
          failure_backoff_minutes: 'Cooldown period after consecutive failures before retrying',
          // Inbox Monitor
          watch_path: 'Directory path monitored for incoming files',
          response_dir: 'Subdirectory pattern where responses are written (excluded from scanning)',
          check_interval_seconds: 'How often (in seconds) to scan the inbox directory for new files',
          batch_size: 'Maximum files to process per scan cycle (1\u201310)',
          effort: 'Processing depth: low (fast), medium (balanced), high (thorough), xhigh (deeper), or max (deepest)',
          timeout_s: 'Max seconds per inbox item processing before timeout',
          // Outreach
          start: 'Quiet hours start \u2014 outreach is held until the window ends (e.g., 22:00). Set start = end (both 00:00, the default) to disable quiet hours entirely. Alerts and blockers always bypass it.',
          end: 'Quiet hours end \u2014 held outreach resumes at this time (e.g., 07:00). A window that crosses midnight is fine. Equal to start means disabled.',
          default: 'Channel for general outreach (morning reports, digests)',
          blocker: 'Channel for blocking/critical alerts that need immediate attention',
          alert: 'Channel for non-blocking alerts and notifications',
          surplus: 'Channel for surplus compute outputs (brainstorms, enrichment)',
          digest: 'Channel for periodic summary digests',
          max_daily: 'Maximum outreach messages per day across all categories',
          surplus_daily: 'Maximum surplus compute messages per day',
          trigger_time: 'Daily time when digest/report delivery fires (e.g., 08:00)',
          timeout_hours: 'Max hours to wait for outreach delivery confirmation',
          poll_interval_minutes: 'How often (in minutes) to check for pending outreach items',
          // Surplus
          interval_minutes: 'How often the surplus dispatch loop runs',
          task_expiry_hours: 'Pending tasks older than this are discarded',
          max_iterations_per_cycle: 'Maximum tasks dispatched per surplus cycle',
          brainstorm_check_hours: 'Hours between brainstorm surplus runs',
          code_index_hours: 'Hours between code indexing runs',
          recon_gather_hours: 'Hours between recon gathering runs',
          maintenance_hours: 'Hours between maintenance task runs',
          analytical_hours: 'Hours between analytical runs (0 = disabled)',
          follow_up_dispatch_minutes: 'Minutes between follow-up dispatch checks',
          memory_extraction_hours: 'Hours between memory extraction runs',
          // Resilience
          transition_count: 'State transitions in window before flagging as flapping',
          window_seconds: 'Time window for flapping detection',
          stabilization_seconds: 'Seconds a service must stay stable after recovery',
          confirmation_probes: 'Health probes required to confirm recovery',
          confirmation_interval_s: 'Seconds between confirmation probes',
          drain_pace_s: 'Seconds between draining queued items',
          embedding_pace_per_min: 'Max embedding operations per minute during recovery',
          queue_overflow_threshold: 'Queue size that triggers overflow alert',
          max_sessions_per_hour: 'Max CC sessions per hour before throttling',
          throttle_threshold_pct: 'API usage percentage that triggers rate throttling',
          // Confidence Gates
          min_confidence: 'Minimum confidence score to accept (0.0\u20131.0)',
          min_separability: 'Minimum separability score for deep reflection (0.0\u20131.0)',
          shadow_mode: 'Log what would be filtered but do not enforce',
          // Updates
          interval_hours: 'Hours between checking for upstream updates',
          auto_apply: 'Automatically apply safe updates without approval',
          allowed_impacts: 'Impact levels eligible for auto-apply',
          backup_before_update: 'Run backup before applying any update',
          // Channels
          default_model: 'Model for new Telegram sessions (fable = most capable, opus = high quality, haiku = fastest)',
          default_effort: 'Effort level for new Telegram sessions (higher = more thorough)',
        },
        _SETTING_CHOICES: {
          provider: ['elevenlabs', 'fish_audio', 'cartesia'],
          model: ['fable', 'opus', 'sonnet', 'haiku'],
          effort: ['low', 'medium', 'high', 'xhigh', 'max'],
          approval_channel: ['telegram', 'email', 'dashboard'],
          default: ['telegram', 'email', 'dashboard'],
          blocker: ['telegram', 'email', 'dashboard'],
          alert: ['telegram', 'email', 'dashboard'],
          surplus: ['telegram', 'email', 'dashboard'],
          digest: ['telegram', 'email', 'dashboard'],
          default_model: ['fable', 'opus', 'sonnet', 'haiku'],
          default_effort: ['low', 'medium', 'high', 'xhigh', 'max'],
        },
        // Per-domain choices and descriptions, consulted before the global maps
        // above: a key such as `mode` or `enabled` means different things in
        // different domains, so a global entry would mislabel the others.
        _DOMAIN_SETTING_CHOICES: {
          file_viewer_secrets: { mode: ['off', 'on'] },
        },
        _DOMAIN_SETTING_DESCS: {
          file_viewer_secrets: {
            enabled: 'Master switch: false keeps the Files tab from showing secrets.env whatever mode says',
            mode: 'on: the Files tab lists, reads and edits secrets.env for a signed-in session, and you get one critical alert. off: refused like every credential file',
          },
        },
        // Shown before a save that leaves the file-viewer secrets setting on.
        _FILE_VIEWER_SECRETS_CONFIRM:
          "Turn on file_viewer_secrets?\n\nWhile it is on, every credential in the install's secrets.env is visible and editable to a signed-in dashboard operator, until it is set back to off.",
        // Display order for settings domains — most important first
        _DOMAIN_ORDER: [
          'channels', 'autonomous_cli_policy', 'ego', 'reflection_models', 'outreach', 'tts',
          'inbox_monitor', 'surplus', 'resilience', 'confidence_gates',
          'updates', 'contribution', 'recon_schedules', 'recon_watchlist', 'recon_sources',
          'autonomy', 'autonomy_rules', 'guardian',
          'model_profiles', 'model_routing', 'content_sanitization',
        ],
        _DOMAIN_LABELS: {
          autonomous_cli_policy: 'Autonomous CLI Policy',
          ego: 'Autonomous Ego', outreach: 'Outreach Pipeline',
          tts: 'Text-to-Speech', inbox_monitor: 'Inbox Monitor',
          surplus: 'Surplus Compute', resilience: 'Resilience',
          confidence_gates: 'Confidence Gates', updates: 'Updates',
          recon_schedules: 'Recon Schedules', recon_watchlist: 'Recon Watchlist',
          recon_sources: 'Recon Sources',
          autonomy: 'Autonomy Levels', autonomy_rules: 'Autonomy Rules',
          guardian: 'Guardian', model_profiles: 'Model Profiles',
          model_routing: 'Model Routing',
          content_sanitization: 'Content Sanitization',
          channels: 'Channels',
          reflection_models: 'Reflection Models',
          contribution: 'Contribution Offers',
        },
        _sortedDomains(domains) {
          const order = this._DOMAIN_ORDER;
          return [...domains].sort((a, b) => {
            const ai = order.indexOf(a.name), bi = order.indexOf(b.name);
            return (ai === -1 ? 999 : ai) - (bi === -1 ? 999 : bi);
          });
        },
        _settingLabel(key) {
          return this._SETTING_LABELS[key] || key.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
        },
        _settingDesc(key, domain) {
          return (this._DOMAIN_SETTING_DESCS[domain] || {})[key] || this._SETTING_DESCS[key] || '';
        },
        _settingChoices(key, domain) {
          return (this._DOMAIN_SETTING_CHOICES[domain] || {})[key] || this._SETTING_CHOICES[key];
        },

        // ── Color helpers for Knowledge & Memory tabs ──────────────
        _domainColor(d) {
          const m = {ai_research:'#60a5fa', professional:'#4ade80', genesis:'#a78bfa',
                     security:'#f87171', finance:'#fbbf24', general:'#94a3b8',
                     career:'#34d399', technology:'#38bdf8', science:'#c084fc'};
          return m[d] || '#6b7280';
        },
        _tierColor(t) {
          return {curated:'#fbbf24', validated:'#4ade80', raw:'#6b7280', promoted:'#60a5fa',
                  extraction_job:'#38bdf8', recon:'#f59e0b', manual:'#a78bfa',
                  ingestion:'#34d399', conversation:'#f472b6', unknown:'#6b7280'}[t] || '#6b7280';
        },
        _memoryTypeColor(t) {
          const m = {episodic_memory:'#60a5fa', semantic_memory:'#4ade80', procedural:'#f59e0b',
                     core_fact:'#a78bfa', episodic:'#60a5fa', semantic:'#4ade80'};
          return m[t] || '#6b7280';
        },

        async fetchRoutingConfig() {
          this.startFetch("routing");
          try {
            const resp = await fetchApi("/api/genesis/routing/config");
            if (resp && resp.ok) {
              this.routingConfig = await resp.json();
              this.finishFetch("routing");
            } else {
              this.failFetch("routing", "Routing config unavailable");
            }
          } catch (e) {
            console.warn("Routing config fetch failed:", e);
            this.failFetch("routing", "Routing config unavailable");
          }
        },

        async fetchApprovals() {
          this.startFetch("approvals");
          try {
            const resp = await fetchApi("/api/genesis/approvals");
            if (resp && resp.ok) {
              this.approvals = await resp.json();
              this.finishFetch("approvals");
            } else {
              this.failFetch("approvals", "Approval queue unavailable");
            }
          } catch (e) {
            console.warn("Approval fetch failed:", e);
            this.failFetch("approvals", "Approval queue unavailable");
          }
        },

        // New panel fetch methods
        async fetchCognitive() {
          this.startFetch("cognitive");
          try {
            const resp = await fetchApi("/api/genesis/cognitive");
            if (resp && resp.ok) {
              this.cognitiveState = await resp.json();
              this.finishFetch("cognitive");
            } else {
              this.failFetch("cognitive", "Cognitive state unavailable");
            }
          } catch (e) {
            console.warn("Cognitive fetch failed:", e);
            this.failFetch("cognitive", "Cognitive state unavailable");
          }
        },

        async fetchEssentialKnowledge() {
          try {
            const resp = await fetchApi("/api/genesis/essential-knowledge");
            if (resp && resp.ok) {
              this.essentialKnowledge = await resp.json();
            }
          } catch (e) {
            console.warn("Essential knowledge fetch failed:", e);
          }
        },

        async fetchAwarenessSignals() {
          this.startFetch("awarenessSignals");
          try {
            const resp = await fetchApi("/api/genesis/awareness/signals");
            if (resp && resp.ok) {
              this.awarenessSignals = await resp.json();
              this.finishFetch("awarenessSignals");
            } else {
              this.failFetch("awarenessSignals", "Awareness signals unavailable");
            }
          } catch (e) {
            console.warn("Awareness signals fetch failed:", e);
            this.failFetch("awarenessSignals", "Awareness signals unavailable");
          }
        },

        async fetchJobHealth() {
          this.startFetch("jobHealth");
          try {
            const resp = await fetchApi("/api/genesis/jobs");
            if (resp && resp.ok) {
              this.jobHealth = await resp.json();
              this.finishFetch("jobHealth");
            } else {
              this.failFetch("jobHealth", "Job health unavailable");
            }
          } catch (e) {
            console.warn("Job health fetch failed:", e);
            this.failFetch("jobHealth", "Job health unavailable");
          }
        },

        async fetchSchedulerData() {
          try {
            const [sysResp, userResp] = await Promise.all([
              fetchApi("/api/genesis/scheduler/system"),
              fetchApi("/api/genesis/scheduler/user"),
            ]);
            if (sysResp && sysResp.ok) this.schedulerData = await sysResp.json();
            if (userResp && userResp.ok) this.userJobs = await userResp.json();
          } catch (e) {
            // Non-critical
          }
        },

        async userJobAction(jobId, action) {
          try {
            const resp = await fetchApi(`/api/genesis/scheduler/user/${jobId}/control`, {
              method: 'POST',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({ action }),
            });
            const data = resp ? await resp.json() : null;
            if (!resp?.ok || data?.success !== true) {
              alert(data?.error || "User job action failed. Check the current job status and retry.");
            }
          } catch (e) {
            alert("User job action failed. Check the current job status and retry.");
          } finally {
            await this.fetchSchedulerData();
          }
        },

        async fetchEvalMetrics() {
          try {
            const resp = await fetchApi("/api/genesis/metrics/compounding");
            if (resp && resp.ok) {
              this.evalMetrics = await resp.json();
            }
          } catch (e) {
            console.warn("Eval metrics fetch failed:", e);
          }
          try {
            const resp = await fetchApi("/api/genesis/eval/subsystem-grades");
            if (resp && resp.ok) {
              this.subsystemGrades = await resp.json();
            }
          } catch (e) {
            console.warn("Subsystem grades fetch failed:", e);
          }
          try {
            const resp = await fetchApi("/api/genesis/eval/bench");
            if (resp && resp.ok) {
              this.benchAB = await resp.json();
            }
          } catch (e) {
            console.warn("Bench A/B fetch failed:", e);
          }
        },

        async fetchAutonomyConfig() {
          this.startFetch("autonomyConfig");
          try {
            const resp = await fetchApi("/api/genesis/autonomy/config");
            if (resp && resp.ok) {
              this.autonomyConfig = await resp.json();
              this.finishFetch("autonomyConfig");
            } else {
              this.failFetch("autonomyConfig", "Autonomy config unavailable");
            }
          } catch (e) {
            console.warn("Autonomy config fetch failed:", e);
            this.failFetch("autonomyConfig", "Autonomy config unavailable");
          }
        },

        async fetchAutonomousCliPolicy() {
          this.startFetch("autonomousCliPolicy");
          try {
            const resp = await fetchApi("/api/genesis/autonomous-cli-policy");
            if (resp && resp.ok) {
              this.autonomousCliPolicy = await resp.json();
              this.finishFetch("autonomousCliPolicy");
            } else {
              this.failFetch("autonomousCliPolicy", "Autonomous CLI policy unavailable");
            }
          } catch (e) {
            console.warn("Autonomous CLI policy fetch failed:", e);
            this.failFetch("autonomousCliPolicy", "Autonomous CLI policy unavailable");
          }
        },

        // Pause / kill switch
        async fetchPauseState() {
          try {
            const resp = await fetchApi("/api/genesis/pause");
            if (resp && resp.ok) {
              const data = await resp.json();
              this.pauseState.paused = data.paused;
              this.pauseState.reason = data.reason;
              this.pauseState.since = data.since;
            }
          } catch (e) { console.warn("Pause state fetch failed:", e); }
        },

        async togglePause() {
          const newState = !this.pauseState.paused;
          const action = newState ? "Pause" : "Resume";
          const pauseMsg = "Pause Genesis?\n\nThis will stop ALL background activity:\n• Reflections\n• Surplus tasks\n• Outreach\n• Inbox monitoring\n\nConversations still work but without background enrichment.\nYou must manually resume via this button or /pause off in Telegram.";
          const resumeMsg = "Resume Genesis?\n\nAll background activity will restart\n(reflections, surplus tasks, outreach, inbox monitoring).";
          if (!(await this.showConfirm(action + " Genesis", newState ? pauseMsg : resumeMsg))) return;
          this.pauseState.toggling = true;
          try {
            const resp = await fetchApi("/api/genesis/pause", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ paused: newState, reason: "Dashboard toggle" }),
            });
            if (resp && resp.ok) {
              await this.fetchPauseState();
            }
          } catch (e) { console.warn("Pause toggle failed:", e); }
          this.pauseState.toggling = false;
        },

        // Service restarts
        async restartBridge() {
          const label = this.health.services?.bridge?.service_label || "Genesis";
          if (!(await this.showConfirm("Restart", `Restart Genesis ${label}?`))) return;
          this._restartingBridge = true;
          try {
            const resp = await fetchApi("/api/genesis/restart/bridge", { method: "POST" });
            if (resp && resp.ok) {
              setTimeout(() => { this._restartingBridge = false; this.fetchHealth(); }, 5000);
            } else {
              // Restarting ourselves kills the connection — a network error
              // or 500 with empty message is expected, not a failure.
              const err = await resp?.json().catch(() => ({}));
              if (!err.message) {
                setTimeout(() => { this._restartingBridge = false; this.fetchHealth(); }, 5000);
              } else {
                alert(`${label} restart failed: ` + err.message);
                this._restartingBridge = false;
              }
            }
          } catch (e) {
            // Network error from the server restarting itself — expected.
            setTimeout(() => { this._restartingBridge = false; this.fetchHealth(); }, 5000);
          }
        },

        async restartHostFramework() {
          const name = this.health.services?.host_framework?.name || "host framework";
          if (!(await this.showConfirm("Restart", `Restart ${name}? The dashboard will reload.`))) return;
          this._restartingHF = true;
          try {
            fetchApi("/api/genesis/restart/host-framework", { method: "POST" });
          } catch (e) { /* server will die — expected */ }
          setTimeout(() => window.location.reload(), 8000);
        },

        // Module & Provider toggles
        async toggleModule(name) {
          try {
            const resp = await fetchApi(`/api/genesis/modules/${name}/toggle`, { method: "POST" });
            if (resp?.ok) {
              await this.fetchModules();
            } else {
              const err = await resp?.json().catch(() => ({}));
              alert("Toggle failed: " + (err.message || "unknown error"));
            }
          } catch (e) { alert("Toggle failed: " + e.message); }
        },

        async toggleProvider(name) {
          try {
            // Send the action the button showed: the polled state it was
            // rendered from can be stale by the time of the click.
            const enabled = this.breakerIsOpen(name);
            const resp = await fetchApi(`/api/genesis/providers/${name}/toggle`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ enabled }),
            });
            if (resp?.ok) {
              await Promise.all([this.fetchProvidersDetail(), this.fetchRoutingConfig()]);
            } else {
              const err = await resp?.json().catch(() => ({}));
              alert("Toggle failed: " + (err.message || "unknown error"));
            }
          } catch (e) { alert("Toggle failed: " + e.message); }
        },

        // Actions

        syncBudgetEditor() {
          const current = this.budgets.find(b => b.budget_type === this.budgetEditor.budget_type);
          this.budgetEditor.limit_usd = current ? Number(current.limit_usd).toFixed(2) : "";
          this.budgetEditor.warning_pct = current ? String(Number(current.warning_pct)) : "0.8";
        },

        selectBudgetType(type) {
          this.budgetEditor.budget_type = type;
          this.budgetEditor.message = null;
          this.budgetEditor.error = null;
          this.syncBudgetEditor();
        },

        async saveBudget() {
          this.budgetEditor.saving = true;
          this.budgetEditor.message = null;
          this.budgetEditor.error = null;
          try {
            const resp = await fetchApi("/api/genesis/budgets", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                budget_type: this.budgetEditor.budget_type,
                limit_usd: Number(this.budgetEditor.limit_usd),
                warning_pct: Number(this.budgetEditor.warning_pct),
              }),
            });
            if (resp?.ok) {
              await this.fetchBudgets();
              this.budgetEditor.message = `Saved ${this.budgetEditor.budget_type} budget`;
            } else {
              this.budgetEditor.error = await this.readApiError(resp, "Budget save failed");
            }
          } catch (e) {
            console.error("Budget save failed:", e);
            this.budgetEditor.error = "Budget save failed";
          } finally {
            this.budgetEditor.saving = false;
          }
        },

        openRoutingEditor(siteId) {
          const config = this.routingConfig?.call_sites?.[siteId];
          if (!config) return;
          this.routingEditor.siteId = siteId;
          this.routingEditor.chainText = (config.chain || []).join(", ");
          this.routingEditor.default_paid = !!config.default_paid;
          this.routingEditor.never_pays = !!config.never_pays;
          this.routingEditor.message = null;
          this.routingEditor.error = null;
        },

        closeRoutingEditor() {
          this.routingEditor.siteId = null;
          this.routingEditor.chainText = "";
          this.routingEditor.default_paid = false;
          this.routingEditor.never_pays = false;
          this.routingEditor.message = null;
          this.routingEditor.error = null;
        },

        async saveRoutingEditor() {
          if (!this.routingEditor.siteId) return;
          this.routingEditor.saving = true;
          this.routingEditor.message = null;
          this.routingEditor.error = null;
          try {
            const chain = this.routingEditor.chainText
              .split(",")
              .map(value => value.trim())
              .filter(Boolean);
            const resp = await fetchApi(`/api/genesis/routing/config/${encodeURIComponent(this.routingEditor.siteId)}`, {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                chain,
                default_paid: !!this.routingEditor.default_paid,
                never_pays: !!this.routingEditor.never_pays,
              }),
            });
            if (resp?.ok) {
              await Promise.all([this.fetchRoutingConfig(), this.fetchHealth(), this.fetchErrorSummary()]);
              this.routingEditor.message = `Saved routing for ${this.routingEditor.siteId}`;
            } else {
              this.routingEditor.error = await this.readApiError(resp, "Routing update failed");
            }
          } catch (e) {
            console.error("Routing update failed:", e);
            this.routingEditor.error = "Routing update failed";
          } finally {
            this.routingEditor.saving = false;
          }
        },

        async reloadRoutingConfig() {
          this.routingEditor.reloading = true;
          this.routingEditor.reloadMessage = null;
          this.routingEditor.reloadError = null;
          try {
            const resp = await fetchApi("/api/genesis/routing/reload", { method: "POST" });
            if (resp?.ok) {
              await Promise.all([this.fetchRoutingConfig(), this.fetchHealth(), this.fetchErrorSummary()]);
              this.routingEditor.reloadMessage = "Routing config reloaded";
            } else {
              this.routingEditor.reloadError = await this.readApiError(resp, "Routing reload failed");
            }
          } catch (e) {
            console.error("Routing reload failed:", e);
            this.routingEditor.reloadError = "Routing reload failed";
          } finally {
            this.routingEditor.reloading = false;
          }
        },

        async resolveApproval(requestId, decision, outreachMsgId = null) {
          const current = this.approvalActions[requestId] || {};
          this.approvalActions = {
            ...this.approvalActions,
            [requestId]: { ...current, saving: true, error: null },
          };
          try {
            const resp = await fetchApi(`/api/genesis/approvals/${encodeURIComponent(requestId)}/resolve`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ decision }),
            });
            if (resp?.ok) {
              this.approvals = this.approvals.filter(req => req.id !== requestId);
              this.approvalActions = {
                ...this.approvalActions,
                [requestId]: { saving: false, error: null },
              };
              this.finishFetch("approvals");
              // Post-resolve follow-ups must not flip the error state — the
              // approval itself already resolved successfully.
              try {
                if (outreachMsgId) {
                  const outcome = decision === "approved" ? "useful" : "not_useful";
                  await fetchApi(`/api/genesis/outreach/${encodeURIComponent(outreachMsgId)}/engage`, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ outcome, response: decision === "approved" ? "approve" : "deny" }),
                  });
                }
                await Promise.all([
                  this.fetchOutreachMessages(),
                  this.fetchApprovals(),
                  this.fetchComms(),
                ]);
              } catch (e) {
                console.error("post-resolve refresh failed", e);
              }
            } else {
              const error = await this.readApiError(resp, "Approval update failed");
              this.approvalActions = {
                ...this.approvalActions,
                [requestId]: { saving: false, error },
              };
            }
          } catch (e) {
            this.approvalActions = {
              ...this.approvalActions,
              [requestId]: { saving: false, error: "Approval update failed" },
            };
          }
        },

        async clearDeferredItem(itemId) {
          this.queueReview.clearingIds = { ...this.queueReview.clearingIds, [itemId]: true };
          this.queueReview.message = null;
          this.queueReview.error = null;
          try {
            const resp = await fetchApi(`/api/genesis/deferred/${encodeURIComponent(itemId)}/clear`, { method: "DELETE" });
            if (resp?.ok) {
              // Brief delay to ensure DB commit propagates before re-fetch
              await new Promise(r => setTimeout(r, 200));
              await Promise.all([this.fetchHealth(), this.fetchErrorSummary()]);
              this.queueReview.message = "Discarded item cleared";
              setTimeout(() => { this.queueReview.message = null; }, 5000);
            } else {
              this.queueReview.error = await this.readApiError(resp, "Unable to clear discarded item");
            }
          } catch (e) {
            console.error("Clear discarded item failed:", e);
            this.queueReview.error = "Unable to clear discarded item";
          } finally {
            const { [itemId]: _, ...rest } = this.queueReview.clearingIds;
            this.queueReview.clearingIds = rest;
          }
        },

        async clearAllDiscardedItems() {
          this.queueReview.clearingAll = true;
          this.queueReview.message = null;
          this.queueReview.error = null;
          try {
            const resp = await fetchApi("/api/genesis/deferred/all/clear", { method: "DELETE" });
            if (resp?.ok) {
              const data = await resp.json();
              await Promise.all([this.fetchHealth(), this.fetchErrorSummary()]);
              this.queueReview.message = `Cleared ${data?.cleared ?? 0} discarded item${data?.cleared === 1 ? "" : "s"}`;
            } else {
              this.queueReview.error = await this.readApiError(resp, "Unable to clear discarded items");
            }
          } catch (e) {
            console.error("Clear all discarded items failed:", e);
            this.queueReview.error = "Unable to clear discarded items";
          } finally {
            this.queueReview.clearingAll = false;
          }
        },

        async openConfigFile(file) {
          // Only the newest open may fill the modal: responses can arrive out of order.
          const seq = this._configOpenSeq = (this._configOpenSeq || 0) + 1;
          const sameFile = this.configModal.loadedName === file.name;
          this.configModal.open = true;
          this.configModal.name = file.name;
          this.configModal.editable = file.editable !== false;
          this.configModal.deletable = !!file.deletable;
          this.configModal.dirty = false;
          this.configModal.saveMessage = null;
          this.configModal.saveError = null;
          if (!sameFile) {
            this.configModal.content = "";
            this.configModal.loadedName = "";
            this.resetModalFetch("configModal");
          }
          this.startModalFetch("configModal");
          try {
            const resp = await fetchApi(`/api/genesis/config-files/${file.name.split('/').map(encodeURIComponent).join('/')}`);
            if (seq !== this._configOpenSeq) return;
            if (resp?.ok) {
              const data = await resp.json();
              if (seq !== this._configOpenSeq) return;
              this.configModal.content = data.content || "(empty file)";
              // A layered identity file (CONVERSATION/STEERING) carries a version
              // that a save sends back, so a stale save is refused, not merged.
              this.configModal.version = data.version || null;
              this.configModal.loadedName = file.name;
              this.configModal.syntax = data.syntax || "markdown";
              this.finishModalFetch("configModal");
              requestAnimationFrame(() => this._initConfigEditor());
            } else {
              this.failModalFetch("configModal", "Config file unavailable");
            }
          } catch (e) {
            if (seq === this._configOpenSeq) this.failModalFetch("configModal", "Config file unavailable");
          }
        },

        _initConfigEditor() {
          const el = document.getElementById("config-ace-editor");
          if (!el || !window.ace) return;
          if (this._configEditor) { this._configEditor.destroy(); this._configEditor = null; }
          // A save still pending for the editor being replaced can no longer clear this.
          this.configModal.saving = false;
          const editor = window.ace.edit(el);
          editor.setTheme("ace/theme/twilight");
          const mode = this.configModal.syntax === "yaml" ? "ace/mode/yaml" : "ace/mode/markdown";
          editor.session.setMode(mode);
          editor.setValue(this.configModal.content, -1);
          editor.setReadOnly(!this.configModal.editable);
          editor.setOptions({ fontSize: "13px", showPrintMargin: false, wrap: true, tabSize: 2 });
          editor.on("change", () => {
            this.configModal.dirty = true;
            this.configModal.saveMessage = null;
            this.configModal.saveError = null;
          });
          this._configEditor = editor;
        },

        async saveConfigFile() {
          if (!this._configEditor || this.configModal.saving) return;
          // The editor this save came from: a response that arrives after the
          // modal was closed or reopened (even on the same file) must not touch
          // the new editor's text, version or state.
          const editor = this._configEditor;
          this.configModal.saving = true;
          this.configModal.saveMessage = null;
          this.configModal.saveError = null;
          const content = this._configEditor.getValue();
          try {
            const resp = await fetchApi(
              `/api/genesis/config-files/${this.configModal.name.split('/').map(encodeURIComponent).join('/')}`,
              { method: "PUT", headers: {"Content-Type": "application/json"},
                body: JSON.stringify({content, version: this.configModal.version}) }
            );
            if (this._configEditor !== editor) return;
            if (resp?.ok) {
              const saved = await resp.json().catch(() => ({}));
              if (this._configEditor !== editor) return;
              this.configModal.version = saved.version || null;
              const resolved = typeof saved.content === "string" ? saved.content : content;
              this.configModal.content = resolved;
              if (editor.getValue() === content) {
                // A layered file comes back as it now resolves (the resolver may
                // add a `---` before the added text); show that, not what was typed.
                if (resolved !== content) editor.setValue(resolved, -1);
                this.configModal.dirty = false;
              } else {
                // Typed while the save was pending: keep it, and keep it unsaved.
                this.configModal.dirty = true;
              }
              this.configModal.saveMessage = this.configModal.dirty
                ? "Saved; your newer edits are not saved yet"
                : saved.replaced
                ? "Saved to this install's local file (it now replaces the shipped text)"
                : "Saved";
            } else {
              const data = await resp.json().catch(() => ({}));
              if (this._configEditor !== editor) return;
              this.configModal.saveError = data.error || "Save failed";
            }
          } catch (e) {
            if (this._configEditor === editor) this.configModal.saveError = "Save failed";
          } finally {
            if (this._configEditor === editor) this.configModal.saving = false;
          }
        },

        async deleteConfigFile() {
          if (!this.configModal.deletable) return;
          if (!(await this.showConfirm("Delete File", `Move ${this.configModal.name} to the Genesis trash? To restore it, find its entry with: python -m genesis.trash list, then run: python -m genesis.trash restore ENTRY`))) return;
          try {
            const resp = await fetchApi(
              `/api/genesis/config-files/${this.configModal.name.split('/').map(encodeURIComponent).join('/')}`,
              { method: "DELETE" }
            );
            if (resp?.ok) {
              this.configFiles = this.configFiles.filter(f => f.name !== this.configModal.name);
              this.closeConfigModal();
            } else {
              const data = await resp.json().catch(() => ({}));
              this.configModal.saveError = data.error || "Delete failed";
            }
          } catch (e) {
            this.configModal.saveError = "Delete failed";
          }
        },

        async closeConfigModal() {
          if (this.configModal.dirty && !(await this.showConfirm("Discard Changes", "You have unsaved changes. Discard?"))) return;
          if (this._configEditor) { this._configEditor.destroy(); this._configEditor = null; }
          this._configOpenSeq = (this._configOpenSeq || 0) + 1;
          this.configModal.saving = false;
          this.configModal.open = false;
          this.configModal.dirty = false;
        },

        // Helpers
        severityColor(severity) {
          const map = { debug: "#666", info: "#ccc", warning: "#f0ad4e", error: "#d9534f", critical: "#ff2d2d" };
          return map[severity] || "#ccc";
        },

        async readApiError(resp, fallback) {
          if (!resp) return fallback;
          try {
            const data = await resp.json();
            return data?.error || data?.message || fallback;
          } catch {
            return fallback;
          }
        },

        startFetch(name) {
          const state = this.fetchState[name];
          if (!state) return;
          state.state = state.lastSuccess ? "refreshing" : "loading";
          // `error` is deliberately NOT cleared here: a retry in flight does not
          // un-fail the attempt before it. Clearing it made the fault disappear
          // for the whole duration of every attempt, which is how a panel that
          // withholds a count on failure showed a confident one anyway — see
          // `refreshFailing` below. Only a SUCCESS clears it (finishFetch).
        },

        finishFetch(name) {
          const state = this.fetchState[name];
          if (!state) return;
          state.state = "healthy";
          state.lastSuccess = Date.now();
          state.error = null;
        },

        failFetch(name, message) {
          const state = this.fetchState[name];
          if (!state) return;
          state.state = state.lastSuccess ? "stale" : "error";
          state.error = message;
        },

        panelState(name) {
          const state = this.fetchState[name];
          return state ? state.state : "unknown";
        },

        // The PHASE a panel's transport is in right now. `refreshFailing` is the
        // FAULT, which is a different question and the one a panel withholding a
        // number needs to ask.
        //
        // `startFetch` moves the phase to "refreshing" for the entire duration
        // of each attempt, so a panel gating on `panelState === 'stale'` shows
        // its number again during every retry. Worse, the retry can outlive the
        // poll interval: api.js backs off up to ~62s on consecutive 5xx while
        // panels poll every 60s, so each in-flight request is superseded by the
        // next before it returns — and a superseded non-throwing response
        // returns early without calling `failFetch`. The phase then never leaves
        // "refreshing" at all, and a sustained server-error outage renders as a
        // confident count with no warning of any kind.
        //
        // The fault survives that because `startFetch` no longer erases it: the
        // first failure records it and only a success clears it. `lastSuccess`
        // distinguishes this from a panel that has never loaded, which is the
        // `loading`/`error` case and has no board to mislabel.
        refreshFailing(name) {
          const state = this.fetchState[name];
          return !!(state && state.error && state.lastSuccess);
        },

        panelStateColor(name) {
          return this.fetchStateColor(this.panelState(name));
        },

        panelStateLabel(name) {
          const state = this.fetchState[name];
          if (!state) return "unknown";
          return state.state;
        },

        panelStatusDetail(name) {
          return this.fetchStatusDetail(this.fetchState[name]);
        },

        resetModalFetch(name) {
          const state = this[name]?.fetch;
          if (!state) return;
          state.state = "idle";
          state.lastSuccess = null;
          state.error = null;
        },

        startModalFetch(name) {
          const state = this[name]?.fetch;
          if (!state) return;
          state.state = state.lastSuccess ? "refreshing" : "loading";
          // Same as `startFetch`, and it is here because the first version of
          // that fix landed on one of the two parallel families. `state.error`
          // is the record of the last COMPLETED attempt; a retry in flight does
          // not un-fail it. Clearing it made every modal's failure text vanish
          // for the duration of each retry — `fetchStatusDetail` renders it and
          // `modalStatusDetail` feeds five modal templates. Only a success
          // clears it (finishModalFetch).
        },

        finishModalFetch(name) {
          const state = this[name]?.fetch;
          if (!state) return;
          state.state = "healthy";
          state.lastSuccess = Date.now();
          state.error = null;
        },

        failModalFetch(name, message) {
          const state = this[name]?.fetch;
          if (!state) return;
          state.state = state.lastSuccess ? "stale" : "error";
          state.error = message;
        },

        fetchStateColor(stateName) {
          const map = {
            healthy: "#4caf50",
            loading: "#2196F3",
            refreshing: "#2196F3",
            stale: "#f0ad4e",
            error: "#d9534f",
            idle: "#666",
            unknown: "#666",
          };
          return map[stateName] || "#666";
        },

        fetchStatusDetail(state) {
          if (!state) return "";
          if (state.state === "stale") {
            const parts = [];
            if (state.error) parts.push(state.error);
            if (state.lastSuccess) parts.push(`last ok ${this.relativeTime(state.lastSuccess)}`);
            return parts.join(" — ");
          }
          if (state.state === "healthy" && state.lastSuccess) {
            return `updated ${this.relativeTime(state.lastSuccess)}`;
          }
          if (state.state === "refreshing" && state.lastSuccess) {
            return `refreshing — last ok ${this.relativeTime(state.lastSuccess)}`;
          }
          return state.error || "";
        },

        modalStateColor(modal) {
          return this.fetchStateColor(modal?.fetch?.state || "unknown");
        },

        modalStateLabel(modal) {
          return modal?.fetch?.state || "unknown";
        },

        modalStatusDetail(modal) {
          return this.fetchStatusDetail(modal?.fetch);
        },

        semanticStateColor(state) {
          // Colors for status DOTS — classified through the same shared
          // chipState() the chips use, so the two surfaces can never disagree
          // about what a state means. Values match the token palette
          // (--ok/--warn/--err); off/idle/unknown keep the historical dot gray.
          const colors = { ok: "#4caf50", warn: "#f0ad4e", err: "#d9534f", stale: "#9e9e9e", action: "#7c4dff", info: "#2196f3", off: "#888" };
          return colors[chipState(state)] || "#888";
        },

        statusReason(fetchName, semantic) {
          const fetchDetail = fetchName ? this.panelStatusDetail(fetchName) : "";
          if (fetchDetail && semantic?.reason) return `${semantic.reason} — ${fetchDetail}`;
          return semantic?.reason || fetchDetail || "";
        },

        infrastructureSemantic() {
          const infra = this.health.infrastructure;
          if (!infra) return { state: "unknown", reason: "infrastructure data unavailable" };
          const probes = Object.values(infra);
          if (!probes.length) return { state: "unknown", reason: "no infrastructure probes reported" };
          if (probes.some(probe => ["error", "down"].includes(probe?.status))) {
            return { state: "error", reason: "one or more infrastructure probes failed" };
          }
          if ((infra.ollama?.missing_models?.length || 0) > 0) {
            return { state: "degraded", reason: "configured Ollama models are missing" };
          }
          if (infra.cc_tmp?.cc_tier === "red" || infra.cc_tmp?.sys_tier === "red") {
            return { state: "error", reason: "temp directory critically full" };
          }
          if (infra.cc_tmp?.cc_tier === "orange" || infra.cc_tmp?.sys_tier === "orange") {
            return { state: "degraded", reason: "temp directory pressure detected" };
          }
          if (probes.some(probe => ["degraded", "fallback", "overdue"].includes(probe?.status))) {
            return { state: "degraded", reason: "one or more infrastructure probes are degraded" };
          }
          if (probes.some(probe => ["unknown", "unavailable"].includes(probe?.status))) {
            return { state: "unknown", reason: "some infrastructure probes have no current data" };
          }
          return { state: "healthy", reason: "infrastructure probes are healthy" };
        },

        ccSemantic() {
          const cc = this.health.cc_sessions;
          if (!cc) return { state: "unknown", reason: "CC session data unavailable" };
          const rt = cc.realtime_status;
          // A hard contingency outage (UNAVAILABLE, never auto-reconciled) outranks
          // fallback: don't paint a red outage yellow if is_fallback is stale.
          if (rt === "UNAVAILABLE") {
            return { state: "error", reason: "CC is unavailable — contingency mode active" };
          }
          // Fallback is more specific than the rate-limit that triggered it, so it
          // takes precedence over the RATE_LIMITED/THROTTLED branch below.
          if (cc.fallback?.is_fallback) {
            return { state: "fallback", reason: `last fallback: ${cc.fallback.fallback || 'a roster peer'} (home model ${(cc.fallback.reason || 'unavailable').replace(/_/g, ' ')})` };
          }
          if (rt === "RATE_LIMITED" || rt === "THROTTLED") {
            return { state: "degraded", reason: `CC is ${rt.toLowerCase().replace('_', '-')}` };
          }
          if (cc.background?.status === "error") {
            return { state: "error", reason: "background CC session health check failed" };
          }
          if ((cc.failed_24h || 0) > 0 || ["warning", "limited"].includes(cc.background?.status)) {
            return { state: "degraded", reason: "recent failed CC sessions detected" };
          }
          if (cc.background?.status === "unknown") {
            return { state: "unknown", reason: "background CC capacity is unknown" };
          }
          return { state: "healthy", reason: "CC sessions are operating normally" };
        },

        costSemantic() {
          const cost = this.health.cost;
          if (!cost) return { state: "unknown", reason: "cost data unavailable" };
          if (cost.budget_status === "ERROR") {
            return { state: "error", reason: "cost tracker returned an error" };
          }
          const cc = this.health.cc_sessions;
          if (cc && (cc.rate_limited_24h || 0) > 0) {
            return { state: "degraded", reason: cc.rate_limited_24h + " rate limit(s) in 24h" };
          }
          if (cost.monthly_usd == null) return { state: "unknown", reason: "cost tracking is unavailable" };
          if (cost.budget_monthly_limit && cost.forecast_monthly_usd > cost.budget_monthly_limit) {
            return { state: "degraded", reason: "forecast exceeds monthly budget" };
          }
          if (cost.budget_monthly_limit && cost.forecast_monthly_usd > cost.budget_monthly_limit * 0.8) {
            return { state: "degraded", reason: "forecast is approaching the monthly budget" };
          }
          return { state: "healthy", reason: "cost usage is within current limits" };
        },

        providerHealthSemantic() {
          // Provider health now derived from api_keys alerts
          const apiKeys = this.health.api_keys;
          if (!apiKeys) return { state: "unknown", reason: "provider data unavailable" };
          const alerts = apiKeys.alerts || [];
          const critical = alerts.filter(a => a.severity === "critical");
          if (critical.length > 0) {
            return { state: "error", reason: critical.map(a => a.message).join("; ") };
          }
          const warnings = alerts.filter(a => a.severity === "warning");
          if (warnings.length > 0) {
            return { state: "degraded", reason: warnings.length + " provider warning(s)" };
          }
          return { state: "healthy", reason: "all providers healthy" };
        },

        queuesSemantic() {
          const queues = this.health.queues;
          if (!queues) return { state: "unknown", reason: "queue data unavailable" };
          // A failed section is replaced by `_or_error` with {status:"error"},
          // which is TRUTHY and carries NO `errors` key — so without this check
          // every depth field below reads 0 and the card falls through to
          // "healthy - queues are clear", directly beside the panel's own
          // "Queue data unavailable" banner, and feeds that false healthy into
          // overallHealthSemantic(). Zeros we never measured are not a clean
          // bill of health.
          if (queues.status === "error") {
            return { state: "unknown", reason: "queue data could not be collected" };
          }
          if ((queues.dead_letters || 0) > 0 || this.discarded.total > 0
              || (queues.deferred_stuck || 0) > 0 || (queues.failed_embeddings || 0) > 0) {
            return { state: "error", reason: "stuck/failed items or dead letters require attention" };
          }
          // Alarm on the recovery-only subset (deferred_recovery, per #909):
          // raw deferred_work counts normal in-flight worklist depth that the
          // backend deliberately excludes from alerting ("cries wolf on every
          // tick"). Batch worklists only count here once stalled past a full
          // drain cycle (STALE_WORKLIST_DAYS), so a genuinely broken drain
          // still surfaces.
          if ((queues.deferred_recovery || 0) > 0) {
            return { state: "degraded", reason: `${queues.deferred_recovery} recovery item(s) backing up` };
          }
          // Honor the backend queue-depth alarm (mcp/health/errors.py
          // _QUEUE_DEPTH_FIELDS emits a WARNING when a depth field exceeds 100):
          // a processing backlog that hasn't yet aged into deferred_stuck still
          // warrants a warning, so the card never reads green while
          // health_alerts warns. Keep the raw deferred_work total suppressed.
          if ((queues.deferred_processing || 0) > 100) {
            return { state: "degraded", reason: `${queues.deferred_processing} items processing (backlog)` };
          }
          const pe = queues.pending_embeddings || 0;
          if (pe > 2000) {
            return { state: "error", reason: `embedding queue critically backed up (${pe} pending)` };
          }
          // >100 matches the backend depth threshold (was >500 — a 101–500 gap
          // where the backend warned but the card read green).
          if (pe > 100) {
            return { state: "degraded", reason: `embedding queue backed up (${pe} pending)` };
          }
          // `errors` is a DIAGNOSTIC channel, not a second answer to "is this
          // counter known". A counter that publishes its own exactness has
          // already answered, and letting a stale error string overrule it
          // renders a precise number beside "some queue counters could not be
          // collected" — the panel contradicting itself. That is the same
          // two-independent-descriptions fork removed one level down (the two
          // flat depth/list keys no surface reads any more), and it reappeared the
          // moment `known` started recovering from whichever read completed:
          // a failed COUNT beside a complete sample is now an EXACT depth.
          //
          // The diagnostics are not suppressed — they stay in the payload and
          // the panel still shows them. They just stop deciding a verdict they
          // no longer describe. Only `discarded` publishes a `known` flag
          // today, so every other counter's error remains its only unknown
          // signal and still decides this; one such error beside a recovered
          // one is enough to keep the section unknown.
          const unresolved = (Array.isArray(queues.errors) ? queues.errors : []).filter(
            (e) => !(this.discarded.known && String(e).startsWith("discarded:")),
          );
          if (unresolved.length > 0) {
            return { state: "unknown", reason: "some queue counters could not be collected" };
          }
          // Queue honesty is DEPTH-based by design; a drain-liveness verdict is
          // intentionally omitted. A dead drainer only harms once work backs up, and
          // the depth checks above (dead_letters / deferred_recovery / deferred_stuck
          // / deferred_processing / pending_embeddings) already catch exactly that.
          // The only durable "drain job" pulse (deferred_work_prune) is a daily 45-day
          // GC, not the drainer — keying liveness on it would measure the wrong thing
          // with a ~4-day threshold, buying a false-red vector for zero coverage gain.
          const worklist = queues.deferred_worklist || 0;
          return { state: "healthy", reason: worklist > 0 ? `queues clear — ${worklist} worklist item(s) in flight` : "queues are clear" };
        },

        reflexSemantic() {
          // Deliberately NOT part of overallHealthSemantic(): a new reflex
          // signal means a bug was DETECTED — the subsystem working, not the
          // system degrading. Only ingestion-pipeline problems (drops) mark
          // this card degraded.
          const reflex = this.health.reflex;
          if (!reflex) return { state: "unknown", reason: "reflex data unavailable" };
          const ing = reflex.ingestor;
          if (!ing) {
            const total = reflex.total_signals || 0;
            return { state: "unknown", reason: `ingestor not running — ${total} stored signal(s)` };
          }
          if (ing.enabled === false) {
            return { state: "unknown", reason: "ingestion disabled (nerve dark by config)" };
          }
          if ((ing.dropped || 0) > 0) {
            return { state: "degraded", reason: `${ing.dropped} event(s) dropped (ingest queue overflow)` };
          }
          const newCount = (reflex.counts || {}).new || 0;
          const total = reflex.total_signals || 0;
          if (newCount > 0) {
            return { state: "healthy", reason: `nerve live — ${newCount} new signal(s) awaiting the diagnose lane` };
          }
          return { state: "healthy", reason: total > 0 ? `nerve live — ${total} signal(s), none new` : "nerve live — no failures detected" };
        },

        surplusSemantic() {
          const surplus = this.health.surplus;
          if (!surplus) return { state: "unknown", reason: "surplus scheduler data unavailable" };
          // Liveness (from the AUTHORITATIVE pulse) precedes the auxiliary activity
          // `status`: the independent idle/activity probe can throw (status="unknown")
          // while the pulse still CONFIRMS a stall — that confirmed stall must surface
          // as an error, not be masked as merely unknown by an early status guard.
          // Fail-LOUD (mirror egoSemantic): a liveness read error, or a scheduler that
          // never recorded a completed cycle (crashed before its first pulse — NOT
          // owned by the job_never_succeeded alarm), is unknown, never green.
          if (surplus.liveness_error) return { state: "unknown", reason: "surplus liveness unavailable (read error or no completed cycle on record)" };
          // Truthful wedged-detector: surplus_dispatch pulses success every ~5 min,
          // so a stale last_success (past the conservative threshold, and not paused)
          // means the dispatch loop stopped firing — a genuine fault the idle-proxy
          // `status` hides (a wedged scheduler reads "idle" → green). Computed
          // server-side from job_health (observability.liveness).
          if (surplus.stalled) return { state: "error", reason: `surplus scheduler stalled — ${surplus.stall_reason || "no recent dispatch"}` };
          // Only now defer to the auxiliary activity probe: liveness was readable and
          // not stalled, so an unknown activity status is genuinely just unknown.
          if (surplus.status === "unknown") return { state: "unknown", reason: "surplus scheduler data unavailable" };
          const failed = surplus.tasks_failed_24h || 0;
          const completed = surplus.tasks_completed_24h || 0;
          if (failed > 0 && completed > 0 && failed / (completed + failed) > 0.2) {
            return { state: "degraded", reason: `surplus failure rate ${Math.round(failed / (completed + failed) * 100)}% (${failed}/${completed + failed})` };
          }
          if (failed > 0 && completed === 0) {
            return { state: "degraded", reason: `${failed} surplus failures, no completions` };
          }
          return { state: "healthy", reason: `surplus scheduler is ${surplus.status}` };
        },

        egoSemantic() {
          const ego = this.egoStatus;
          if (!ego || ego.status === "not_bootstrapped") return { state: "unknown", reason: "ego data unavailable" };
          if (!ego.enabled) return { state: "unknown", reason: "ego disabled by config" };
          // Check both egos' cadence state via the per-ego data
          const ue = ego.egos?.user_ego;
          const ge = ego.egos?.genesis_ego;
          const ueCad = ue?.cadence;
          const geCad = ge?.cadence;
          // Total-cessation (scheduler death): the ego_heartbeat pulse went stale.
          // The MOST authoritative ego signal — evaluate it BEFORE the auxiliary
          // per-ego liveness/gated collectors below, so a CONFIRMED dead scheduler
          // still turns the tile red even when an unrelated collector is degraded
          // (otherwise a confirmed death gets masked as "unknown"). Fail-LOUD on a
          // broken read (unknown), then flag a genuinely dead scheduler as error.
          // Blind spot the per-ego intent-lag `stalled` below cannot see — on total
          // cessation both ego timestamps freeze together, the lag never opens, and
          // the tile would otherwise read green (the 3-day-dead-ego-shows-healthy
          // bug). Scheduler-level: shared across both ego managers (see routes/ego.py).
          if (ego.ego_heartbeat_error) {
            return { state: "unknown", reason: "ego heartbeat data unavailable (read error)" };
          }
          if (ego.ego_heartbeat_stale) {
            const hrs = ego.ego_heartbeat_age_s ? Math.round(ego.ego_heartbeat_age_s / 3600) : "?";
            return { state: "error", reason: `ego scheduler stopped — no heartbeat in ${hrs}h` };
          }
          // Fail-LOUD, not fail-green: if the liveness/gated read itself errored,
          // `stalled` defaulted to false — surfacing that as healthy would
          // recreate the exact false-green this instrumentation exists to kill.
          // Report unknown so a broken collector never reads as "all good".
          if (ueCad?.liveness_error || geCad?.liveness_error ||
              ueCad?.gated_error || geCad?.gated_error) {
            return { state: "unknown", reason: "ego liveness data unavailable (read error)" };
          }
          // Circuit breaker on either ego
          if (ueCad?.consecutive_failures >= 3 || geCad?.consecutive_failures >= 3) {
            const which = (ueCad?.consecutive_failures >= 3 ? "CEO" : "") +
                          (geCad?.consecutive_failures >= 3 ? (ueCad?.consecutive_failures >= 3 ? " + COO" : "COO") : "");
            return { state: "error", reason: `circuit open (${which})` };
          }
          // Truthful liveness: a STALLED ego (no completed cycle well past its
          // cadence, and not gated/paused) is a genuine fault. It must never read
          // healthy just because the consumer loop task is alive or next_fire_at
          // keeps sliding — the exact 3-day-deadlock-shows-green bug. `stalled`
          // is computed server-side from job_health.last_success (ego.liveness),
          // conservative thresholds so a legitimate backoff never false-reds.
          if (ueCad?.stalled || geCad?.stalled) {
            const which = (ueCad?.stalled ? "CEO" : "") +
                          (geCad?.stalled ? (ueCad?.stalled ? " + COO" : "COO") : "");
            const reason = (ueCad?.stalled ? ueCad?.stall_reason : geCad?.stall_reason) || "no recent cycle";
            return { state: "error", reason: `${which} stalled — ${reason}` };
          }
          // Fallback to modal cadence if per-ego data not available yet
          const cadence = this.egoModal.cadence;
          if (!ue && cadence?.available) {
            if (cadence.consecutive_failures >= 3) return { state: "error", reason: `circuit open (${cadence.consecutive_failures} failures)` };
            if (cadence.is_paused) return { state: "degraded", reason: "ego paused" };
          }
          if (ueCad?.is_paused && geCad?.is_paused) {
            return { state: "degraded", reason: "both egos paused" };
          }
          if (ueCad?.is_paused || geCad?.is_paused) {
            const which = ueCad?.is_paused ? "CEO" : "COO";
            return { state: "degraded", reason: `${which} paused` };
          }
          // Gated on a pending CLI approval: a legitimate wait on the user (gate
          // ON), surfaced as a to-do, never healthy and never a fault.
          if (ueCad?.gated || geCad?.gated) {
            const which = ueCad?.gated ? "CEO" : "COO";
            return { state: "needs action", reason: `${which} waiting on CLI approval` };
          }
          // Proposals piling up: this is a review queue awaiting the user, not
          // a fault. Surface it as "needs action" (distinct from degraded) so it
          // reads as a to-do, not a system problem.
          if (ego.pending_proposals > 5) {
            return { state: "needs action", reason: `${ego.pending_proposals} pending approvals — needs action` };
          }
          return { state: "healthy", reason: ego.focus_summary || "ego active" };
        },

        servicesSemantic() {
          const services = this.health.services;
          if (!services || services.status === "unknown") return { state: "unknown", reason: "service status unavailable" };
          const svcLabel = (services?.bridge?.service_label || "Genesis").toLowerCase();
          // A deploy intentionally stops/restarts the server. Suppress only the
          // TRANSIENT signals it causes (the server briefly "activating"; the fresh
          // server's empty sentinel heartbeat reading stale — the latter already
          // suppressed server-side). GENUINE faults (host-framework down, watchdog
          // restart-loop, an escalated/investigating sentinel) must still win, so the
          // neutral "deploying" verdict is returned LAST — only if nothing real is wrong.
          const deploying = !!services?.deploying;
          // Host framework health
          const hf = services?.host_framework;
          if (hf?.detected && (hf.status === "down" || hf.status === "error")) {
            return { state: "error", reason: `${hf.name} is ${hf.status}` };
          }
          // During a deploy the server is legitimately restarting — suppress ONLY
          // the transient systemd states (activating/deactivating/reloading). A
          // genuinely failed/inactive unit still reads red (e.g. update.sh's
          // direct-serve fallback can leave the systemd unit failed while a bare
          // process serves the dashboard).
          const svcState = services?.bridge?.active_state;
          const svcTransient = deploying && ["activating", "deactivating", "reloading"].includes(svcState);
          if (svcState && svcState !== "active" && !svcTransient) {
            if (svcState === "unknown") {
              return { state: "unknown", reason: `${svcLabel} service state is unknown` };
            }
            return { state: "error", reason: `${svcLabel} service is not active` };
          }
          if (services?.watchdog_timer?.active_state && services.watchdog_timer.active_state !== "active") {
            if (services.watchdog_timer.active_state === "unknown") {
              return { state: "unknown", reason: "watchdog timer state is unknown" };
            }
            return { state: "error", reason: "watchdog timer is not active" };
          }
          if (hf?.detected && hf.status === "degraded") {
            return { state: "degraded", reason: `${hf.name} is degraded` };
          }
          if ((services?.watchdog?.consecutive_failures || 0) > 3) {
            const wd = services.watchdog;
            return { state: "degraded", reason: `watchdog: ${wd.consecutive_failures} repeated restarts (${wd.last_reason || 'unknown'})` };
          }
          // Sentinel — container-side guardian. Below liveness checks above so a
          // dead bridge/timer/host_framework still wins; an escalated Sentinel
          // paints the card red, an in-flight investigation paints it degraded.
          const sentinel = services?.sentinel;
          if (sentinel?.enabled) {
            if (sentinel.is_stale) {
              return { state: "degraded", reason: `sentinel stale — last heartbeat ${Math.round((sentinel.staleness_s || 0) / 60)}m ago` };
            }
            if (sentinel.current_state === "escalated") {
              return { state: "error", reason: "sentinel escalated — CC diagnosis failed" };
            }
            if (["investigating", "remediating", "awaiting_dispatch_approval", "awaiting_action_approval"].includes(sentinel.current_state)) {
              const label = sentinel.current_state.startsWith("awaiting") ? "awaiting approval" : sentinel.current_state;
              return { state: "degraded", reason: `sentinel ${label}` };
            }
          }
          // Nothing genuine is wrong — surface the in-progress deploy as neutral
          // (info) rather than a false "healthy" mid-restart.
          if (deploying) return { state: "deploying", reason: "deploy in progress" };
          return { state: "healthy", reason: `${svcLabel} and watchdog services are active` };
        },

        containerSemantic() {
          const mem = this.health.infrastructure?.container_memory;
          const disk = this.health.infrastructure?.disk;
          const cpu = this.health.infrastructure?.cpu;
          // "down" is the memory block's worst status; rank it with "error".
          const stateRank = { error: 3, down: 3, degraded: 2, unknown: 1, unavailable: 1, healthy: 0 };

          // Memory assessment (primary — OOM kills). Status already folds in
          // sustained memory PSI server-side; report PSI when it's the driver.
          let memState = "healthy", memReason = "container resources within safe limits";
          const memPct = (mem?.anon_pct ?? mem?.used_pct);
          const memFull60 = mem?.pressure?.full_avg60;
          if (!mem || ["unknown", "unavailable"].includes(mem.status)) {
            memState = "unknown"; memReason = "container memory data unavailable";
          } else if (mem.status === "down" || memPct > 85) {
            memState = "error";
            memReason = (memFull60 >= 30)
              ? "memory stalling work (PSI " + memFull60.toFixed(0) + "%)"
              : "memory in danger zone (" + memPct.toFixed(0) + "%)";
          } else if (mem.status === "degraded" || memPct > 75) {
            memState = "degraded";
            memReason = (memFull60 >= 10)
              ? "memory pressure elevated (PSI " + memFull60.toFixed(0) + "%)"
              : "memory usage elevated (" + memPct.toFixed(0) + "%)";
          }

          // Disk assessment (secondary — write failures)
          let diskState = "healthy", diskReason = "";
          if (disk && disk.free_pct != null) {
            const usedPct = 100 - disk.free_pct;
            if (usedPct > 90) {
              diskState = "error"; diskReason = "disk critically full (" + usedPct.toFixed(0) + "%)";
            } else if (usedPct > 85) {
              diskState = "degraded"; diskReason = "disk usage high (" + usedPct.toFixed(0) + "%)";
            }
          }

          // CPU assessment (utilization % from used_pct — NOT loadavg).
          let cpuState = "healthy", cpuReason = "";
          if (cpu && (cpu.status === "degraded" || cpu.status === "error")) {
            cpuState = cpu.status;
            const cpuFull60 = cpu.pressure?.full_avg60;
            cpuReason = "CPU " + cpu.status + " (" + (cpu.used_pct ?? 0).toFixed(0) + "% used"
              + ((cpuFull60 >= 1) ? ", stall " + cpuFull60.toFixed(0) + "%" : "") + ")";
          }

          // PID budget assessment (per-user slice TasksMax — the 'Cannot fork'
          // guard). Status is computed server-side; report it when it drives.
          let pidState = "healthy", pidReason = "";
          const pids = this.health.infrastructure?.pids;
          if (pids && (pids.status === "degraded" || pids.status === "error") && pids.pct != null) {
            pidState = pids.status;
            pidReason = "PID budget " + pids.status + " (" + (pids.scope ? pids.scope + " " : "")
              + pids.pct.toFixed(0) + "%, " + pids.current + "/" + pids.max + " tasks)";
          }

          // Worst-of — memory, disk, CPU, or PID budget, whichever is worst.
          let worst = { state: memState, reason: memReason };
          for (const c of [{ state: diskState, reason: diskReason }, { state: cpuState, reason: cpuReason }, { state: pidState, reason: pidReason }]) {
            if ((stateRank[c.state] || 0) > (stateRank[worst.state] || 0)) worst = c;
          }
          return worst;
        },

        awarenessSemantic() {
          const awareness = this.health.awareness;
          if (!awareness) return { state: "unknown", reason: "awareness data unavailable" };
          if (awareness.status === "overdue") {
            return { state: "error", reason: "awareness loop is overdue (>6 min)" };
          }
          if (awareness.status === "no_ticks") {
            return { state: "error", reason: "awareness loop has never ticked — system may not be running" };
          }
          if (awareness.status === "unknown") {
            return { state: "unknown", reason: "awareness loop has no current tick data" };
          }
          if ((awareness.critical_bypasses_24h || 0) > 0) {
            return { state: "degraded", reason: "critical bypasses were recorded recently" };
          }
          return { state: "healthy", reason: "awareness loop is ticking normally" };
        },

        outreachSemantic() {
          const outreach = this.health.outreach_stats;
          if (!outreach || outreach.status === "unknown") {
            return { state: "unknown", reason: "outreach metrics unavailable" };
          }
          return { state: "healthy", reason: outreach.total > 0 ? "recent outreach activity recorded" : "no outreach sent in the last 7 days" };
        },

        conversationSemantic() {
          const conversation = this.health.conversation;
          if (!conversation || conversation.status === "unknown" || conversation.last_user_message_age_s == null) {
            return { state: "unknown", reason: "conversation activity is unavailable" };
          }
          return { state: "healthy", reason: "conversation activity is available" };
        },

        mcpSemantic() {
          const servers = this.health.mcp_servers;
          if (!servers) return { state: "unknown", reason: "MCP server data unavailable" };
          const values = Object.values(servers);
          if (!values.length) return { state: "unknown", reason: "no MCP servers reported" };
          if (values.some(info => info.status === "error")) {
            return { state: "error", reason: "one or more MCP servers are failing" };
          }
          if (values.some(info => info.status !== "up")) {
            return { state: "degraded", reason: "one or more MCP servers are only partially available" };
          }
          return { state: "healthy", reason: "MCP servers are available" };
        },

        apiKeysSemantic() {
          const apiKeys = this.health.api_keys;
          if (!apiKeys) return { state: "unknown", reason: "API key data unavailable" };
          const keys = apiKeys.providers || apiKeys;
          const vals = Object.values(keys);
          // Convention: red = a provider's API is present but NOT working
          // (breaker open / out of credits) → error, regardless of criticality.
          const red = vals.filter(info => info.key_health === "red").length;
          if (red > 0) {
            return { state: "error", reason: `${red} provider API(s) not working (e.g. out of credits)` };
          }
          // A MISSING key is graded by the backend criticality layer: it only
          // becomes a warning/critical alert when the provider is load-bearing
          // (sole/systemic + non-free). A missing key for a dormant or
          // fallback-only provider is benign. Trust that verdict — the same
          // alerts array providerHealthSemantic() reads — instead of degrading
          // on raw yellow dots (which flagged benign unconfigured providers).
          const alerts = apiKeys.alerts || [];
          const critical = alerts.filter(a => a.severity === "critical");
          if (critical.length > 0) {
            return { state: "error", reason: critical.map(a => a.message).join("; ") };
          }
          const warnings = alerts.filter(a => a.severity === "warning");
          if (warnings.length > 0) {
            return { state: "degraded", reason: warnings.map(a => a.message).join("; ") };
          }
          // Benign: keys may be unconfigured but none are load-bearing.
          const yellow = vals.filter(info => info.key_health === "yellow").length;
          if (yellow > 0) {
            return { state: "healthy", reason: `provider keys healthy — ${yellow} unconfigured (none load-bearing)` };
          }
          return { state: "healthy", reason: "provider keys are configured and working" };
        },

        overallHealthSemantic() {
          // Aggregate all semantic health signals into one overall status
          const checks = [
            this.infrastructureSemantic(),
            this.providerHealthSemantic(),
            this.servicesSemantic(),
            this.awarenessSemantic(),
            this.surplusSemantic(),
            this.queuesSemantic(),
            ...(this.egoStatus?.enabled ? [this.egoSemantic()] : []),
          ];
          const hasError = checks.some(c => c.state === "error");
          const hasDegraded = checks.some(c => c.state === "degraded" || c.state === "fallback");
          const hasUnknown = checks.some(c => c.state === "unknown");
          // "needs action" is not a fault — it means Genesis is waiting on the
          // user (e.g. pending approvals). It NEVER degrades overall health; it
          // rides along as an appended note on whatever the real status is.
          const actionReasons = checks.filter(c => c.state === "needs action").map(c => c.reason);
          const actionNote = actionReasons.length ? ` · ${actionReasons.join("; ")}` : "";
          if (hasError) {
            const reasons = checks.filter(c => c.state === "error").map(c => c.reason);
            return { state: "error", reason: reasons.join("; ") + actionNote };
          }
          if (hasDegraded) {
            const reasons = checks.filter(c => c.state === "degraded" || c.state === "fallback").map(c => c.reason);
            return { state: "degraded", reason: reasons.join("; ") + actionNote };
          }
          if (hasUnknown) {
            return { state: "unknown", reason: "some subsystems have unknown status" + actionNote };
          }
          return { state: "healthy", reason: "all core subsystems operational" + actionNote };
        },

        routingSemantic() {
          const sites = this.health.call_sites || {};
          const routing = Object.values(sites).filter(s => s.routing !== false);
          if (!routing.length) return { state: "unknown", reason: "routing data unavailable" };
          if (routing.some(site => site.status === "down")) {
            return { state: "error", reason: "one or more call sites are down" };
          }
          if (this.fallbackCallSiteCount > 0) {
            return { state: "fallback", reason: "one or more call sites are running on fallback providers" };
          }
          if (routing.some(site => site.status === "degraded")) {
            return { state: "degraded", reason: "one or more call sites are degraded" };
          }
          if (routing.some(site => site.status === "warning")) {
            return { state: "degraded", reason: "recent routing failures detected on one or more call sites" };
          }
          return { state: "healthy", reason: "call sites are using their primary routes" };
        },

        probeStatusColor(probe) {
          // Color Rule: GREEN = primary/healthy, YELLOW = fallback/degraded, RED = error/down, GRAY = unknown
          const map = {
            healthy: "#4caf50", active: "#4caf50",     // GREEN: confirmed working
            degraded: "#f0ad4e", fallback: "#f0ad4e", warning: "#f0ad4e",  // YELLOW: working but not ideal
            idle: "#888", unknown: "#666",              // GRAY: no data or inactive
            down: "#d9534f", error: "#d9534f",         // RED: broken
            up: "#4caf50",                              // GREEN: MCP server up
            unavailable: "#666",                        // GRAY: not applicable
            local: "#2196F3", configured: "#4caf50",   // API key states
            missing: "#d9534f",                         // API key missing
          };
          if (typeof probe === "string") return map[probe] || "#666";
          if (probe?.status) return map[probe.status] || "#666";
          // Disk: derive status from free_pct
          if (probe?.free_pct != null) {
            if (probe.free_pct >= 20) return "#4caf50";
            if (probe.free_pct > 10) return "#f0ad4e";
            return "#d9534f";
          }
          // CC tmp: derive from cc_tier/sys_tier
          if (probe?.cc_tier != null || probe?.sys_tier != null) {
            const worst = [probe.cc_tier, probe.sys_tier].includes("red") ? "red"
              : [probe.cc_tier, probe.sys_tier].includes("orange") ? "orange" : "green";
            if (worst === "red") return "#d9534f";
            if (worst === "orange") return "#f0ad4e";
            return "#4caf50";
          }
          return "#666";
        },

        // Display label for infrastructure probe keys: the internal dict key stays
        // canonical (e.g. "ambient"); only the surfaced name is user-facing. The
        // ambient-capture edge bridge is shown as "Voice Bridge" on the card.
        // Infrastructure probes ordered failed-first so operators see problems at
        // the top of the card. Severity is derived from probeStatusColor so the
        // sort order always matches the status dots the user sees (RED > YELLOW >
        // GRAY > GREEN). Rebuilds an object rather than an array: infra keys are
        // non-integer strings, so insertion order is preserved and the existing
        // `(probe, name) in ...` template iterates in sorted order unchanged.
        get sortedInfrastructure() {
          const infra = this.health.infrastructure;
          if (!infra || typeof infra !== "object") return infra;
          const rankOf = (probe) => (
            { "#d9534f": 3, "#f0ad4e": 2, "#888": 1, "#666": 1 }[this.probeStatusColor(probe)] ?? 0
          );
          // Array.prototype.sort is stable in modern engines → within-rank order
          // stays as the backend emitted it.
          const sorted = Object.entries(infra).sort((a, b) => rankOf(b[1]) - rankOf(a[1]));
          const out = {};
          for (const [name, probe] of sorted) out[name] = probe;
          return out;
        },

        infraLabel(name) {
          // cc_slots renders in its own dedicated "Claude Code Sessions" section
          // (it's an array, not a probe) and is excluded from the probe grid; the
          // label here is defensive in case infraLabel is ever called for it.
          const labels = { ambient: "Voice Bridge", cc_slots: "Claude Code Sessions", internet: "Internet" };
          return labels[name] || name;
        },

        keyHealthColor(c) {
          // API-key health convention: green = configured + working,
          // yellow = key missing/unconfigured, red = present but NOT working
          // (circuit breaker open — incl. out of credits), gray = disabled.
          return ({ green: "#4caf50", yellow: "#f0ad4e", red: "#d9534f", gray: "#888" })[c] || "#666";
        },

        get groupedConfigFiles() {
          const groups = {};
          for (const f of this.configFiles) {
            if (!groups[f.category]) groups[f.category] = [];
            groups[f.category].push(f);
          }
          return groups;
        },

        sessionStatusColor(status) {
          const map = { active: "#2196F3", completed: "#4caf50", failed: "#d9534f", expired: "#999" };
          return map[status] || "#666";
        },

        sessionTypeLabel(type) {
          const map = { foreground: "FG", background_reflection: "Refl", background_task: "Task" };
          return map[type] || type;
        },

        formatDuration(ms) {
          if (!ms) return "-";
          const s = Math.round(ms / 1000);
          if (s < 60) return `${s}s`;
          return `${Math.floor(s / 60)}m ${s % 60}s`;
        },

        formatAgeSeconds(seconds) {
          // DURATION formatter (a quantity composed into prose: "45s old",
          // "oldest 3m") — NOT a timestamp age. The fmtAge contract's
          // "just now" bucket is for standalone ages and reads broken when
          // composed ("just now old"), so this keeps duration semantics.
          if (seconds == null) return "-";
          if (seconds < 60) return `${Math.round(seconds)}s`;
          if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
          if (seconds < 86400) return `${Math.round(seconds / 3600)}h`;
          return `${Math.round(seconds / 86400)}d`;
        },

        formatTime(isoStr) {
          if (!isoStr) return "-";
          try { return new Date(isoStr).toLocaleTimeString("en-US", { hour12: false }); } catch { return isoStr; }
        },

        formatDateTime(isoStr) {
          if (!isoStr) return "-";
          try {
            const d = new Date(isoStr);
            return d.toLocaleDateString("en-US", { month: "short", day: "numeric" })
              + " " + d.toLocaleTimeString("en-US", { hour12: false, hour: "2-digit", minute: "2-digit" });
          } catch { return isoStr; }
        },

        relativeTime(value) {
          // Delegates to the shared fmtAge contract (spec §3.4):
          // just now (<90s) / Nm / Nh / Nd — no "ago" suffix, one format everywhere.
          return fmtAge(value);
        },

        // Map an ego proposal's ego_source to a display label. Eval sources
        // (j9_eval, gauntlet) get real names so they never render as a bare
        // "Ego". Kept in sync with ego/proposals.py::_EGO_LABELS.
        egoSourceLabel(src) {
          return ({
            genesis_ego_cycle: "Genesis",
            user_ego_cycle: "User",
            j9_eval: "Eval",
            gauntlet: "Gauntlet",
          })[src] || "Ego";
        },

        // Provenance labels for the directives/goals visibility panels.
        // ego_target = which ego a directive steers; origin = who owns a goal.
        egoTargetLabel(t) {
          return ({ genesis_ego: "Genesis", user_ego: "User" })[t] || t || "?";
        },
        goalOriginLabel(o) {
          return ({ genesis_ego: "Genesis", user: "User" })[o] || o || "?";
        },

        // Acknowledge-only eval rows (j9/gauntlet) — never approvable. Kept in
        // sync with ego/types.py::INFORMATIONAL_ACTION_TYPES.
        isInformationalProposal(p) {
          return ["j9_regression", "gauntlet_regression"].includes(
            p && p.action_type,
          );
        },

        // 5-state chip helpers over the shared status semantics (spec §3.3).
        // Layered onto the existing .status-chip pill: chip--* supplies the
        // canonical color + background tint; the glyph is color-blind support.
        semanticChipClass(state) {
          return `chip--${chipState(state)}`;
        },

        semanticChipGlyph(state) {
          return chipGlyph(chipState(state));
        },

        approvalActionState(requestId) {
          return this.approvalActions[requestId] || { saving: false, error: null };
        },

        approvalActionLabel(req) {
          return req?.context_data?.action_label || req?.description || req?.action_type || "Approval request";
        },

        approvalFallbackLabel(req) {
          const context = req?.context_data || {};
          const model = context.model || "claude -p";
          const effort = context.effort ? ` (${context.effort})` : "";
          return `${model}${effort}`;
        },

        approvalReasonLabel(req) {
          const context = req?.context_data || {};
          if (context.api_error) return context.api_error;
          if (context.api_call_site_id) return `API route ${context.api_call_site_id} exhausted`;
          return "CLI fallback requires manual approval";
        },

        groupQueueItems(items) {
          const groups = new Map();
          for (const item of (items || [])) {
            const key = [item.site || "unknown", item.reason || "unknown", item.type || "unknown"].join("::");
            if (!groups.has(key)) {
              groups.set(key, {
                key,
                site: item.site || "unknown",
                reason: item.reason || "unknown",
                type: item.type || "unknown",
                count: 0,
                maxAgeSeconds: 0,
                items: [],
              });
            }
            const group = groups.get(key);
            group.count += 1;
            group.maxAgeSeconds = Math.max(group.maxAgeSeconds, item.age_s || 0);
            group.items.push(item);
          }
          return Array.from(groups.values()).sort((a, b) => {
            if (b.count !== a.count) return b.count - a.count;
            if (b.maxAgeSeconds !== a.maxAgeSeconds) return b.maxAgeSeconds - a.maxAgeSeconds;
            return a.site.localeCompare(b.site);
          });
        },

        get deferredQueueGroups() {
          return this.groupQueueItems(this.health.queues?.deferred_items || []);
        },

        // The ONE reader of the discarded-queue payload in this file.
        //
        // The backend reconciles the uncapped depth and the LIMIT-20 review
        // sample into a single object, so nothing here chooses between two
        // numbers that can disagree — that fork, spread across four render
        // surfaces, generated three rounds of bugs (2026-08-30): a 148-deep
        // queue displayed as 20, a populated backlog with its clear-all button
        // hidden, an empty-state message above rows it was listing.
        //
        // This normalises only for TRANSPORT damage — an old server with no
        // `discarded` object, a section replaced wholesale by an error marker,
        // a non-numeric total — never to re-derive a value the backend already
        // decided. `known` distinguishes a measured zero from an unmeasured one,
        // which is what lets the panel avoid claiming "nothing awaiting review"
        // for a state it never observed.
        get discarded() {
          const d = this.health?.queues?.discarded;
          if (!d || typeof d !== "object") {
            // Absent: an older server, or `_or_error` replaced the whole queues
            // section. Either way this is "we do not know", never a clean zero.
            return { known: false, total: 0, totalLabel: "0+", sample: [], truncated: false };
          }
          const sample = Array.isArray(d.sample) ? d.sample : [];
          const known = d.known === true && Number.isFinite(d.total);
          // A non-finite total would make `> 0` and `=== 0` BOTH false, so the
          // panel would render neither the list nor the empty state while the
          // button read "Clear all NaN". The max() floor keeps the printed
          // number from falling below the rows actually on screen, which would
          // put "no items awaiting review" directly above a populated list.
          const reported = Number.isFinite(d.total) ? d.total : sample.length;
          const total = Math.max(reported, sample.length);
          // Prefer the producer's own truncation verdict: it knows the sample
          // hit its cap, which is invisible here when a failed count leaves
          // total === sample.length. Fall back to comparing only if the field
          // is missing (an older server).
          const truncated = d.sample_truncated === true || total > sample.length;
          // `total` is a FLOOR when the depth could not be read: the count
          // contributes nothing, so it collapses to the rows in hand. Render
          // sites take `totalLabel`, never the raw number — the "of 20" half of
          // "showing 20 of 20" for a 148-row queue came from printing a floor
          // as though it were a measurement, and every new expression that
          // printed it could make that mistake again.
          const totalLabel = known ? String(total) : total + "+";
          return { known, total, totalLabel, sample, truncated };
        },

        get discardedQueueGroups() {
          return this.groupQueueItems(this.discarded.sample);
        },

        get routingProviderList() {
          return Object.keys(this.routingConfig?.providers || {});
        },

        // The one place IN THIS STORE that reads breaker state. (The two
        // neural-monitor pages parse `cb_states` in their own plain <script>
        // blocks and are already lowercase-correct; they are not reachable from
        // here, so this is not a global chokepoint.)
        //
        // `routes/routing.py` emits `cb.state.value`, and ProviderState is a
        // StrEnum with LOWERCASE values ("closed"/"open"/"half_open"). Four
        // consumers compared against an UPPERCASE literal, never equal —
        // so the provider dot rendered green, the toggle button read "disable",
        // and the Provider Keys dot stayed green no matter what the breaker was
        // actually doing. The dashboard was structurally incapable of showing a
        // tripped breaker, which is a likelier reason a 3-day provider outage
        // went unnoticed than any missing alarm.
        //
        // Comparing case-insensitively in ONE helper makes that class of bug
        // unrepresentable at the call sites, rather than fixing it four times
        // and waiting for a fifth to be written.
        breakerState(providerName) {
          const raw = (this.routingConfig?.cb_states || {})[providerName];
          return String(raw ?? "").toLowerCase();
        },

        breakerIsOpen(providerName) {
          return this.breakerState(providerName) === "open";
        },

        // Three-state verdict for rendering. HALF_OPEN is PROBATION, not
        // failure: any failure while half-open trips it straight back to open,
        // so a half-open breaker has had no failure since it entered that
        // state. Painting it the same amber as "failing right now" overstated
        // the problem — and after the probe-heal change a provider can sit
        // half-open indefinitely, so this stopped being a rare case.
        //   failing    — open: real calls failing, not routed to at all
        //   unverified — half-open: routable, awaiting its next trial
        //   healthy    — closed
        // Falls back to the 2-state reading when `cb_detail` is absent (an
        // older server, or a cached payload), so it can never render worse
        // than before.
        breakerVerdict(providerName) {
          const state = this.breakerState(providerName);
          if (state === "open") return "failing";
          if (state === "half_open") return "unverified";
          return "healthy";
        },

        // WHY it is unverified — "call" (real calls failed) or "probe" (a health
        // probe could not reach it). Null when not applicable or unknown.
        breakerOpenedBy(providerName) {
          const d = (this.routingConfig?.cb_detail || {})[providerName];
          return d && typeof d === "object" ? (d.opened_by ?? null) : null;
        },

        breakerTooltip(providerName) {
          const verdict = this.breakerVerdict(providerName);
          if (verdict === "healthy") return "Circuit breaker closed — provider healthy";
          const by = this.breakerOpenedBy(providerName);
          if (verdict === "failing") {
            return by === "probe"
              ? "Circuit breaker OPEN — health probe could not reach this provider"
              : "Circuit breaker OPEN — real calls are failing; not being routed to";
          }
          return by === "call"
            ? "Unverified — real calls failed; still in rotation and will be retried on the next call"
            : "Unverified — a health probe could not reach it; awaiting the next probe";
        },

        providerCbState(providerName) {
          const sites = this.health.call_sites || {};
          for (const [, site] of Object.entries(sites)) {
            for (const p of (site.chain_health || [])) {
              if (p.provider === providerName) return p.state;
            }
          }
          return null;
        },

        providerCallSites(providerName) {
          const sites = this.health.call_sites || {};
          const result = [];
          for (const [siteId, site] of Object.entries(sites)) {
            if ((site.chain_health || []).some(p => p.provider === providerName)) {
              result.push(siteId);
            }
          }
          return result;
        },

        providerFallbackActive(providerName) {
          const sites = this.health.call_sites || {};
          const usingSites = [];
          for (const [siteId, site] of Object.entries(sites)) {
            if ((site.chain_health || []).some(p => p.provider === providerName)) {
              usingSites.push(site);
            }
          }
          if (usingSites.length === 0) return false;
          return usingSites.every(site =>
            (site.chain_health || []).some(p => p.provider !== providerName && p.state === 'closed')
          );
        },

        get subsystems() {
          return ["", "routing", "awareness", "surplus", "memory", "health",
                  "perception", "learning", "inbox", "reflection", "providers", "web", "outreach", "dashboard"];
        },

        get fallbackCallSites() {
          const sites = this.health.call_sites || {};
          return Object.entries(sites).filter(([, site]) => {
            const chain = site.chain_health || [];
            return site.active_provider && chain.length > 0 && site.active_provider !== chain[0].provider;
          }).map(([id]) => id);
        },
        get fallbackCallSiteCount() {
          return this.fallbackCallSites.length;
        },

        get pendingApprovalCount() {
          return this.approvals.length;
        },

        get badApiKeyCount() {
          const apiKeysData = this.health.api_keys || {};
          const keys = apiKeysData.providers || apiKeysData;
          const sites = this.health.call_sites || {};
          // "failed" keys always count. "missing" keys only count if they
          // are causing a specific call site to be degraded/down/on-fallback.
          const missingProviders = new Set(
            Object.entries(keys)
              .filter(([, info]) => info.status === "missing")
              .map(([name]) => name)
          );
          const missingCausingPain = new Set();
          if (missingProviders.size > 0) {
            for (const site of Object.values(sites)) {
              const chain = site.chain_health || [];
              const onFallback = site.active_provider && chain.length > 0 && site.active_provider !== chain[0].provider;
              const degraded = site.status === "degraded" || site.status === "down";
              if (onFallback || degraded) {
                for (const link of chain) {
                  if (missingProviders.has(link.provider)) {
                    missingCausingPain.add(link.provider);
                  }
                }
              }
            }
          }
          const failedCount = Object.values(keys).filter(info => info.status === "failed").length;
          return failedCount + missingCausingPain.size;
        },

        get attentionItems() {
          const items = [];
          const allAlerts = this.errorSummary.active_alerts || [];
          const criticalAlerts = allAlerts.filter(a => a.severity === "CRITICAL");
          const warningAlerts = allAlerts.filter(a => a.severity === "WARNING");
          const activeGroups = (this.errorSummary.groups || []).filter(g => g.still_active).length;
          if (criticalAlerts.length > 0) {
            items.push({ level: "critical", title: `${criticalAlerts.length} critical alert${criticalAlerts.length === 1 ? "" : "s"}`, detail: criticalAlerts.map(a => a.message).slice(0, 3).join("; "), href: "/genesis/errors" });
          }
          if (warningAlerts.length > 0) {
            items.push({ level: "warning", title: `${warningAlerts.length} system warning${warningAlerts.length === 1 ? "" : "s"}`, detail: `${warningAlerts.length} call site${warningAlerts.length === 1 ? "" : "s"} on fallback or degraded`, href: "/genesis/errors" });
          }
          if (activeGroups > 0) {
            items.push({ level: "warning", title: `${activeGroups} active error group${activeGroups === 1 ? "" : "s"}`, detail: "grouped warnings/errors across events, dead letters, or deferred work", href: "/genesis/errors" });
          }
          if (this.errorSummary.partial) {
            const failed = (this.errorSummary.sources_failed || []).join(", ");
            items.push({ level: "warning", title: "Error data incomplete", detail: `some error sources did not load (${failed}); counts may understate reality`, href: "/genesis/errors" });
          }
          if ((this.health.queues?.dead_letters || 0) > 0) {
            items.push({ level: "critical", title: `${this.health.queues.dead_letters} dead letters`, detail: "requests exhausted all fallback providers; open the errors view to inspect", href: "/genesis/errors" });
          }
          if (this.discarded.total > 0) {
            // Singular only for a MEASURED one: "1+ discarded item" would be
            // wrong, since a floor of 1 means one or more.
            items.push({ level: "warning", title: `${this.discarded.totalLabel} discarded item${this.discarded.total === 1 && this.discarded.known ? "" : "s"}`, detail: "work was dropped and can be reviewed or cleared below", href: "#queue-review", tab: "overview", anchor: "queue-review" });
          }
          // Fallback call sites are already captured in the warningAlerts
          // bucket above (severity=WARNING from health_alerts). The dedicated
          // card was removed to avoid duplication — "14 warnings" + "14 on
          // fallback" was confusing. Click the warnings card → /genesis/errors
          // for details.
          if (this.pendingApprovalCount > 0) {
            items.push({ level: "warning", title: `${this.pendingApprovalCount} pending approval${this.pendingApprovalCount === 1 ? "" : "s"}`, detail: "autonomous CLI fallbacks are waiting for operator action", href: "#chat", tab: "chat", onClick: () => { this.commsTab = 'approvals'; this.fetchApprovals(); } });
          }
          if (this.badApiKeyCount > 0) {
            items.push({ level: "critical", title: `${this.badApiKeyCount} provider key issue${this.badApiKeyCount === 1 ? "" : "s"}`, detail: "missing or failed provider credentials detected", href: null });
          }
          if (this.costSemantic().state === "degraded") {
            items.push({ level: "warning", title: "Budget pressure rising", detail: this.costSemantic().reason, href: "#budget-controls", tab: "config", anchor: "budget-controls" });
          }
          // Update availability
          if (this.updateStatus?.update_available) {
            const u = this.updateStatus.update_available;
            const label = u.target_tag || (u.commits_behind + " commit" + (u.commits_behind === 1 ? "" : "s") + " behind");
            items.push({ level: "info", title: `Update available (${label})`, detail: "go to Backup & Updates to apply", href: "#update-section", tab: "backup", anchor: "update-section" });
          }
          if (this.updateStatus?.last_update?.status === "rolled_back" || this.updateStatus?.last_update?.status === "failed") {
            items.push({ level: "warning", title: "Last update failed", detail: this.updateStatus.last_update.failure_reason || "check Backup & Updates tab", href: "#update-section", tab: "backup", anchor: "update-section" });
          }
          if (this.updateStatus?.last_update?.status === "crashed_recovered") {
            items.push({ level: "warning", title: "Last update crashed (recovered by bootstrap)", detail: this.updateStatus.last_update.failure_reason || "check Backup & Updates tab", href: "#update-section", tab: "backup", anchor: "update-section" });
          }
          for (const [name, state] of Object.entries(this.fetchState)) {
            if (state.state === "stale" || state.state === "error") {
              items.push({
                level: state.state === "error" ? "critical" : "warning",
                title: `${name} panel ${state.state}`,
                detail: state.error || (state.lastSuccess ? `last ok ${this.relativeTime(state.lastSuccess)}` : "no successful fetch yet"),
                href: null,
              });
            }
          }
          return items.slice(0, 8);
        },

        attentionLevelColor(level) {
          const map = { critical: "#d9534f", warning: "#f0ad4e", info: "#2196F3" };
          return map[level] || "#666";
        },

        async fetchSurplusDetail() {
          this.startModalFetch("surplusModal");
          try {
            const resp = await fetchApi("/api/genesis/surplus/detail");
            if (resp?.ok) {
              this.surplusModal.data = await resp.json();
              this.finishModalFetch("surplusModal");
            } else {
              this.failModalFetch("surplusModal", "Surplus detail unavailable");
            }
          } catch {
            this.failModalFetch("surplusModal", "Surplus detail unavailable");
          }
        },

        async fetchCcSessionsDetail() {
          this.startModalFetch("ccSessionsModal");
          try {
            const resp = await fetchApi("/api/genesis/cc-sessions/detail");
            if (resp?.ok) {
              this.ccSessionsModal.data = await resp.json();
              this.finishModalFetch("ccSessionsModal");
            } else {
              this.failModalFetch("ccSessionsModal", "CC session detail unavailable");
            }
          } catch {
            this.failModalFetch("ccSessionsModal", "CC session detail unavailable");
          }
        },

        // ── Sessions tab (session-manager PR-4b cockpit) ──
        // List pane shares /cc-sessions/detail with the overview modal — one
        // payload, drift bounded by construction.
        async fetchSessionsTab() {
          this.startModalFetch("sessionsTab");
          try {
            const resp = await fetchApi("/api/genesis/cc-sessions/detail");
            if (resp?.ok) {
              this.sessionsTab.data = await resp.json();
              this.finishModalFetch("sessionsTab");
            } else {
              this.failModalFetch("sessionsTab", "CC session detail unavailable");
            }
          } catch {
            this.failModalFetch("sessionsTab", "CC session detail unavailable");
          }
        },

        openSessionRow(s) {
          const id = s.cc_session_id || s.id;
          this.sessionsTab.selectedId = id;
          this.sessionsTab.detail = null;
          this.sessionsTab.detailError = null;
          this.fetchSessionCharter(id);
        },

        async resolvePulseAnnotation(a, status) {
          if (status === "rejected" && !confirm("Reject this pulse proposal? It counts against fuzzy precision.")) return;
          this.sessionsTab.resolvingId = a.id;
          try {
            const resp = await fetchApi(`/api/genesis/cc-sessions/pulse/${encodeURIComponent(a.id)}/resolve`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ status }),
            });
            if (resp?.ok && this.sessionsTab.selectedId) {
              await this.fetchSessionCharter(this.sessionsTab.selectedId, { silent: true });
              this.fetchSessionsTab();
            } else if (resp && !resp.ok) {
              const body = await resp.json().catch(() => ({}));
              alert(`Pulse resolve failed: ${body.error || resp.status}`);
            }
          } catch {
            alert("Pulse resolve failed: network error");
          }
          this.sessionsTab.resolvingId = null;
        },

        async fetchSessionCharter(ccSessionId, opts = {}) {
          try {
            const resp = await fetchApi(`/api/genesis/cc-sessions/${encodeURIComponent(ccSessionId)}/charter`);
            if (resp?.ok) {
              // Discard a stale response if the user clicked another row meanwhile
              if (this.sessionsTab.selectedId === ccSessionId) {
                this.sessionsTab.detail = await resp.json();
                this.sessionsTab.detailError = null;
              }
            } else if (!opts.silent && this.sessionsTab.selectedId === ccSessionId) {
              this.sessionsTab.detailError = resp?.status === 404 ? "No charter or session row for this id." : "Session detail unavailable.";
            }
          } catch {
            if (!opts.silent && this.sessionsTab.selectedId === ccSessionId) {
              this.sessionsTab.detailError = "Session detail unavailable.";
            }
          }
        },

        async fetchEgoStatus() {
          try {
            const resp = await fetchApi("/api/genesis/ego/status");
            if (resp?.ok) { this.egoStatus = await resp.json(); }
          } catch { /* silent — card shows unknown */ }
        },

        async fetchEgoDetail() {
          this.startModalFetch("egoModal");
          // Refresh the shared directives/goals panels alongside the modal open.
          this.fetchEgoDirectivesGoals();
          try {
            const [statusR, cadenceR, cyclesR, proposalsR, followUpsR, vcrR] = await Promise.all([
              fetchApi("/api/genesis/ego/status"),
              fetchApi("/api/genesis/ego/cadence"),
              fetchApi("/api/genesis/ego/cycles"),
              fetchApi("/api/genesis/ego/proposals/all"),
              fetchApi("/api/genesis/ego/follow-ups"),
              fetchApi("/api/genesis/ego/vcr"),
            ]);
            if (statusR?.ok) this.egoStatus = await statusR.json();
            if (cadenceR?.ok) this.egoModal.cadence = await cadenceR.json();
            if (cyclesR?.ok) this.egoModal.cycles = await cyclesR.json();
            if (proposalsR?.ok) this.egoModal.proposals = await proposalsR.json();
            if (followUpsR?.ok) this.egoModal.followUps = await followUpsR.json();
            if (vcrR?.ok) this.egoModal.vcr = await vcrR.json();
            this.finishModalFetch("egoModal");
          } catch {
            this.failModalFetch("egoModal", "Ego detail unavailable");
          }
        },

        async resolveEgoProposal(id, status, response) {
          try {
            // Pin the resolve to the revision we rendered (optimistic-concurrency
            // guard). Looked up from the same list the buttons render from; if
            // absent, we omit it and the server resolves unguarded (as before).
            const prop = (this.egoModal.proposals || []).find((p) => p.id === id);
            const payload = { status, response: response || "" };
            if (prop && prop.revision_num != null) payload.revision_num = prop.revision_num;
            const resp = await fetchApi("/api/genesis/ego/proposals/" + id + "/resolve", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload),
            });
            if (resp?.ok) {
              this.egoModal.rejectingId = null;
              this.egoModal.rejectReason = "";
              this.egoModal.resolveError = "";
              await this.fetchEgoDetail();
            } else if (resp && resp.status === 409) {
              // The proposal was revised since it was rendered — surface a
              // re-review prompt and refresh so the user sees the new revision.
              let msg = "This proposal was revised — re-review before resolving.";
              try { const d = await resp.json(); if (d && d.message) msg = d.message; } catch {}
              this.egoModal.resolveError = msg;
              await this.fetchEgoDetail();
            }
          } catch (e) { console.warn("Proposal resolve failed:", e); }
        },

        // Directives + own/user goals — populated on Chat-tab entry, on ego-modal
        // open, and after a retire. Not polled: these change rarely, so a 15s
        // loop would be wasted work.
        async fetchEgoDirectivesGoals() {
          try {
            const [dR, gR] = await Promise.all([
              fetchApi("/api/genesis/ego/directives"),
              fetchApi("/api/genesis/ego/goals"),
            ]);
            // Normalize to the guaranteed {active,resolved} / {user,genesis_ego}
            // shape so a drifted payload can never break the panel templates.
            if (dR?.ok) { const d = await dR.json(); this.egoDirectives = { active: d.active || [], resolved: d.resolved || [] }; }
            if (gR?.ok) { const g = await gR.json(); this.egoGoals = { user: g.user || [], genesis_ego: g.genesis_ego || [] }; }
          } catch { /* silent — panels show empty */ }
        },

        // User-driven retire of a standing directive (marks it cancelled).
        async retireDirective(id) {
          this.retiringDirectiveId = id;
          try {
            const resp = await fetchApi("/api/genesis/ego/directives/" + id + "/resolve", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ status: "cancelled" }),
            });
            if (resp?.ok) { await this.fetchEgoDirectivesGoals(); }
          } catch (e) {
            console.warn("Directive retire failed:", e);
          } finally {
            this.retiringDirectiveId = null;
          }
        },

        async fetchOutreachMessages() {
          this.startModalFetch("outreachModal");
          try {
            const [msgResp, approvalResp] = await Promise.all([
              fetchApi("/api/genesis/outreach/messages?limit=20"),
              fetchApi("/api/genesis/approvals").catch(() => null),
            ]);
            if (msgResp?.ok) {
              this.outreachModal.messages = await msgResp.json();
              this.outreachModal.pendingApprovals = approvalResp?.ok ? await approvalResp.json() : [];
              this.finishModalFetch("outreachModal");
            } else {
              this.failModalFetch("outreachModal", "Outreach history unavailable");
            }
          } catch {
            this.failModalFetch("outreachModal", "Outreach history unavailable");
          }
        },

        // Find a pending approval that matches a blocker outreach message
        findMatchingApproval(msg) {
          if (msg.category !== 'blocker') return null;
          const approvals = this.outreachModal.pendingApprovals || [];
          // Match by signal_type → action_type mapping
          for (const a of approvals) {
            // CLI fallback approvals: signal_type contains 'cli_approval' or 'approval'
            if (msg.signal_type === 'cli_approval' && a.action_type === 'autonomous_cli_fallback') return a;
            // Generic: match topic substring
            if (a.description && msg.topic && a.description.includes(msg.topic.slice(0, 30))) return a;
          }
          return null;
        },

        async approveAllPending() {
          try {
            const resp = await fetchApi("/api/genesis/approvals/approve-all", {
              method: "POST", headers: {"Content-Type": "application/json"},
            });
            if (resp?.ok) {
              // Optimistic clear for instant visual feedback
              this.approvals = [];
              this.commsPendingApprovals = [];
              this.outreachModal.pendingApprovals = [];
              // Confirm from server
              await Promise.all([
                this.fetchOutreachMessages(),
                this.fetchApprovals(),
                this.fetchComms(),
              ]);
            }
          } catch (e) { console.error("approve-all failed", e); }
        },

        async engageOutreach(id, outcome, response) {
          try {
            const body = {outcome};
            if (response) body.response = response;
            await fetchApi("/api/genesis/outreach/" + id + "/engage", {
              method: "POST", headers: {"Content-Type": "application/json"},
              body: JSON.stringify(body)
            });
            await this.fetchOutreachMessages();
          } catch (e) { console.error("engage failed", e); }
        },

        async fetchMcpTools() {
          this.startModalFetch("mcpModal");
          try {
            const resp = await fetchApi("/api/genesis/mcp/tools");
            if (resp?.ok) {
              this.mcpModal.data = await resp.json();
              this.finishModalFetch("mcpModal");
            } else {
              this.failModalFetch("mcpModal", "MCP tool inventory unavailable");
            }
          } catch {
            this.failModalFetch("mcpModal", "MCP tool inventory unavailable");
          }
        },
      });
    });
