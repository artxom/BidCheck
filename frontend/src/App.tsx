import React, { useState, useEffect, useCallback } from 'react';
import { api } from './api';
import { getOfflineSnapshot } from './snapshot';
import { useTheme } from './theme';
import { TopToolbar } from './components/TopToolbar';
import { Sidebar } from './components/Sidebar';
import { MasterChatPane } from './components/MasterChatPane';
import { InspectorPane, type InspectorTab } from './components/InspectorPane';
import { SettingsModal } from './components/SettingsModal';
import { SetupGate } from './components/SetupGate';
import { resolveSetupStatus } from './utils/setupHelpers';
import { Loader2 } from 'lucide-react';
import type {
  AppSettings,
  ChatMessage,
  ChecklistItem,
  DeterministicFinding,
  InspectionReport,
  OutlineSectionLite,
  ProjectDetail,
  ProjectListItem,
  ProviderPreset,
  RoleDefinition,
  ScoringCriterionItem,
  ScoringPlan,
  SetupStatus,
  TelemetrySnapshot,
  WorkspaceSample,
} from './types';

export const App: React.FC = () => {
  const snapshot = getOfflineSnapshot();
  const isSnapshot = Boolean(snapshot);
  const { themeMode, resolvedTheme, setThemeMode, toggleLightDark } = useTheme();
  const [sidebarOpen, setSidebarOpen] = useState(() =>
    isSnapshot ? false : typeof window !== 'undefined' ? window.innerWidth >= 980 : true,
  );
  const [wideSplitViewport, setWideSplitViewport] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1080 : true,
  );
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [setupChecked, setSetupChecked] = useState<boolean>(() => isSnapshot);
  const [setupPayload, setSetupPayload] = useState<{
    settings: AppSettings;
    setupStatus: SetupStatus;
    presets: ProviderPreset[];
    roles: RoleDefinition[];
  } | null>(null);
  const [setupError, setSetupError] = useState<string | null>(null);
  const [workbenchReady, setWorkbenchReady] = useState<boolean>(() => isSnapshot);
  const [toastError, setToastError] = useState<string | null>(null);
  const [projects, setProjects] = useState<ProjectListItem[]>([]);
  const [activeProject, setActiveProject] = useState<ProjectDetail | null>(
    () => snapshot?.project ?? null,
  );
  const [samples, setSamples] = useState<WorkspaceSample[]>([]);
  const [cacheMb, setCacheMb] = useState(0);

  const [inspectorTab, setInspectorTab] = useState<InspectorTab>(() =>
    snapshot?.project.report ? 'report' : 'live',
  );
  const [selectedItem, setSelectedItem] = useState<ChecklistItem | null>(null);
  const [selectedCriterion, setSelectedCriterion] = useState<ScoringCriterionItem | null>(null);
  const [selectedFinding, setSelectedFinding] = useState<DeterministicFinding | null>(null);
  const [selectedSectionId, setSelectedSectionId] = useState<string | null>(null);
  const [outline, setOutline] = useState<OutlineSectionLite[]>(() => snapshot?.outline ?? []);
  const [detFindings, setDetFindings] = useState<DeterministicFinding[]>(
    () => snapshot?.deterministic_findings ?? [],
  );

  const [uploadingRole, setUploadingRole] = useState<'tender' | 'response' | 'scoring' | null>(null);
  const [uploadPct, setUploadPct] = useState(0);
  const [sendingChat, setSendingChat] = useState(false);
  const [exportingHtml, setExportingHtml] = useState(false);

  const showError = useCallback((msg: string) => {
    setToastError(msg);
    window.setTimeout(() => {
      setToastError((cur) => (cur === msg ? null : cur));
    }, 3500);
  }, []);

  const refreshProjectList = useCallback(async () => {
    const res = await api.listProjects();
    setProjects(res.projects);
    return res.projects;
  }, []);

  const loadOutline = useCallback(async (projId: string) => {
    try {
      const res = await api.getOutline(projId);
      setOutline(res.sections);
      setDetFindings(res.deterministic_findings);
    } catch {
      setOutline([]);
      setDetFindings([]);
    }
  }, []);

  const selectProject = useCallback(
    async (projId: string) => {
      const res = await api.getProject(projId);
      setActiveProject(res.project);
      setSelectedItem(null);
      setSelectedCriterion(null);
      setSelectedFinding(null);
      setSelectedSectionId(null);
      setInspectorTab(res.project.report ? 'report' : 'live');
      if (res.project.response_doc) {
        loadOutline(projId);
      } else {
        setOutline([]);
        setDetFindings([]);
      }
    },
    [loadOutline],
  );

  const isConfigured = isSnapshot || Boolean(setupPayload?.setupStatus?.is_configured);

  const bootstrapWorkbench = useCallback(async () => {
    const sampleRes = await api.listWorkspaceSamples();
    setSamples(sampleRes.samples);

    const list = await refreshProjectList();
    if (list.length > 0) {
      await selectProject(list[0].id);
    } else {
      const created = await api.createProject();
      await refreshProjectList();
      setActiveProject(created.project);
    }
    setWorkbenchReady(true);
  }, [refreshProjectList, selectProject]);

  const loadInitialSetup = useCallback(async () => {
    setSetupError(null);
    setSetupChecked(false);
    try {
      const settingsRes = await api.getSettings();
      const resolvedStatus = resolveSetupStatus(
        settingsRes.setup_status,
        settingsRes.settings,
        settingsRes.roles,
      );
      setCacheMb(settingsRes.storage?.cache_mb ?? 0);
      setSetupPayload({
        settings: settingsRes.settings,
        setupStatus: resolvedStatus,
        presets: settingsRes.presets || [],
        roles: settingsRes.roles || [],
      });
      setSetupChecked(true);
      if (resolvedStatus.is_configured) {
        await bootstrapWorkbench();
      }
    } catch (err) {
      setSetupError(err instanceof Error ? err.message : '无法连接本地服务');
      setSetupChecked(true);
    }
  }, [bootstrapWorkbench]);

  // Desktop single-window lifecycle channel (active on both SetupGate and Workbench; skipped in offline snapshots)
  useEffect(() => {
    if (isSnapshot) return;
    const es = new EventSource('/api/lifecycle/stream');
    const notifyClosing = () => {
      try {
        es.close();
        navigator.sendBeacon?.('/api/lifecycle/closing');
      } catch {
        // ignore
      }
    };
    window.addEventListener('pagehide', notifyClosing);
    window.addEventListener('beforeunload', notifyClosing);
    return () => {
      window.removeEventListener('pagehide', notifyClosing);
      window.removeEventListener('beforeunload', notifyClosing);
      es.close();
    };
  }, [isSnapshot]);

  // Initial setup gate check (blocks workbench until API & model configuration is complete)
  useEffect(() => {
    if (isSnapshot) return;
    loadInitialSetup();
  }, [isSnapshot, loadInitialSetup]);

  // Global macOS shortcuts (Cmd+, Settings, Cmd+\ Sidebar) & responsive viewport tracking
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (!isSnapshot && isConfigured && (e.metaKey || e.ctrlKey) && e.key === ',') {
        e.preventDefault();
        setSettingsOpen((v) => !v);
      } else if (isConfigured && (e.metaKey || e.ctrlKey) && e.key === '\\') {
        e.preventDefault();
        setSidebarOpen((v) => !v);
      }
    };
    const threshold = 960;
    let prevWide = window.innerWidth >= threshold;
    const onResize = () => {
      if (!isSnapshot) {
        const nowWide = window.innerWidth >= threshold;
        if (prevWide && !nowWide) {
          setSidebarOpen(false);
        }
        prevWide = nowWide;
      }
      setWideSplitViewport(window.innerWidth >= 1080);
    };

    window.addEventListener('keydown', onKeyDown);
    window.addEventListener('resize', onResize);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('resize', onResize);
    };
  }, [isSnapshot, isConfigured]);

  // Real-time SSE connection per active project (only active once setup is completed)
  useEffect(() => {
    const projId = activeProject?.id;
    if (isSnapshot || !isConfigured || !projId) return;

    const es = new EventSource(`/api/projects/${projId}/events`);

    es.addEventListener('telemetry', (ev) => {
      const tel: TelemetrySnapshot = JSON.parse((ev as MessageEvent).data);
      setActiveProject((prev) =>
        prev && prev.id === projId ? { ...prev, stage: tel.stage, telemetry: tel } : prev,
      );
      setProjects((prev) =>
        prev.map((p) =>
          p.id === projId
            ? {
                ...p,
                stage: tel.stage,
                progress_pct: tel.progress_pct,
                total_tokens: tel.total_tokens,
              }
            : p,
        ),
      );
    });

    es.addEventListener('item_updated', (ev) => {
      const updatedItem: ChecklistItem = JSON.parse((ev as MessageEvent).data);
      setActiveProject((prev) => {
        if (!prev || prev.id !== projId) return prev;
        const exists = prev.checklist.some((i) => i.item_id === updatedItem.item_id);
        const nextList = exists
          ? prev.checklist.map((i) => (i.item_id === updatedItem.item_id ? updatedItem : i))
          : [...prev.checklist, updatedItem];
        return { ...prev, checklist: nextList };
      });
      setSelectedItem((prev) => (prev?.item_id === updatedItem.item_id ? updatedItem : prev));
    });

    es.addEventListener('checklist_replaced', (ev) => {
      const payload: { items: ChecklistItem[] } = JSON.parse((ev as MessageEvent).data);
      setActiveProject((prev) =>
        prev && prev.id === projId ? { ...prev, checklist: payload.items } : prev,
      );
      setSelectedItem((prev) =>
        prev ? payload.items.find((i) => i.item_id === prev.item_id) ?? null : null,
      );
      refreshProjectList();
      api.getProject(projId).then((r) => {
        setActiveProject((cur) =>
          cur && cur.id === projId
            ? {
                ...cur,
                name: r.project.name,
                target_lot: r.project.target_lot,
                response_doc: r.project.response_doc,
              }
            : cur,
        );
      });
    });

    es.addEventListener('chat_message', (ev) => {
      const msg: ChatMessage = JSON.parse((ev as MessageEvent).data);
      setActiveProject((prev) => {
        if (!prev || prev.id !== projId) return prev;
        if (prev.messages.some((m) => m.id === msg.id)) return prev;
        return { ...prev, messages: [...prev.messages, msg] };
      });
    });

    es.addEventListener('scoring_plan_updated', (ev) => {
      const nextPlan: ScoringPlan = JSON.parse((ev as MessageEvent).data);
      setActiveProject((prev) =>
        prev && prev.id === projId ? { ...prev, scoring_plan: nextPlan } : prev,
      );
      setSelectedCriterion((prev) =>
        prev
          ? nextPlan.criteria.find((c) => c.criterion_id === prev.criterion_id) ?? null
          : null,
      );
    });

    es.addEventListener('report_ready', (ev) => {
      const rep: InspectionReport = JSON.parse((ev as MessageEvent).data);
      setActiveProject((prev) =>
        prev && prev.id === projId ? { ...prev, report: rep, stage: 'completed' } : prev,
      );
      setInspectorTab('report');
      refreshProjectList();
    });

    es.addEventListener('doc_mounted', () => {
      loadOutline(projId);
      refreshProjectList();
    });

    return () => {
      es.close();
    };
  }, [isSnapshot, isConfigured, activeProject?.id, loadOutline, refreshProjectList]);

  const handleCreateProject = async () => {
    const res = await api.createProject();
    await refreshProjectList();
    setActiveProject(res.project);
    setOutline([]);
    setDetFindings([]);
    setSelectedItem(null);
    setSelectedCriterion(null);
    setSelectedFinding(null);
    setInspectorTab('live');
  };

  const handleDeleteProject = async (id: string) => {
    await api.deleteProject(id);
    const list = await refreshProjectList();
    if (activeProject?.id === id) {
      if (list.length > 0) {
        await selectProject(list[0].id);
      } else {
        await handleCreateProject();
      }
    }
  };

  const handleUploadFile = async (role: 'tender' | 'response', file: File) => {
    if (!activeProject) return;
    setUploadingRole(role);
    setUploadPct(0);
    try {
      const res = await api.uploadDocument(activeProject.id, role, file, setUploadPct);
      setActiveProject(res.project);
      if (res.project.response_doc) loadOutline(activeProject.id);
      await refreshProjectList();
      const sRes = await api.getSettings();
      setCacheMb(sRes.storage.cache_mb);
    } catch (err) {
      showError(err instanceof Error ? err.message : '导入失败');
    } finally {
      setUploadingRole(null);
      setUploadPct(0);
    }
  };

  const handleMountSample = async (role: 'tender' | 'response' | 'scoring', filename: string) => {
    if (!activeProject) return;
    setUploadingRole(role);
    setUploadPct(60);
    try {
      const res = await api.mountLocalSample(activeProject.id, role, filename);
      setActiveProject(res.project);
      if (res.project.response_doc) loadOutline(activeProject.id);
      await refreshProjectList();
    } catch (err) {
      showError(err instanceof Error ? err.message : '挂载失败');
    } finally {
      setUploadingRole(null);
      setUploadPct(0);
    }
  };

  const handleUploadScoringFile = async (file: File) => {
    if (!activeProject) return;
    setUploadingRole('scoring');
    setUploadPct(0);
    try {
      const res = await api.uploadScoringTable(activeProject.id, file, setUploadPct);
      setActiveProject(res.project);
      await refreshProjectList();
    } catch (err) {
      showError(err instanceof Error ? err.message : '评分表导入失败');
    } finally {
      setUploadingRole(null);
      setUploadPct(0);
    }
  };

  const handleDeleteScoringFile = async () => {
    if (!activeProject) return;
    try {
      const res = await api.deleteScoringTable(activeProject.id);
      setActiveProject(res.project);
      await refreshProjectList();
    } catch (err) {
      showError(err instanceof Error ? err.message : '移除评分表失败');
    }
  };

  const handleSendMessage = async (msg: string) => {
    if (!activeProject) return;
    const pid = activeProject.id;
    setSendingChat(true);
    try {
      const res = await api.sendChat(pid, msg);
      setActiveProject((prev) => (prev && prev.id === pid ? res.project : prev));
      refreshProjectList();
    } catch (err) {
      const detail = err instanceof Error ? err.message : '发送失败';
      setActiveProject((prev) => {
        if (!prev || prev.id !== pid) return prev;
        if (prev.messages.some((m) => m.msg_type === 'error' && m.content.includes(detail))) {
          return prev;
        }
        return prev;
      });
      showError(detail);
    } finally {
      setSendingChat(false);
    }
  };

  const handleTriggerPlan = async (targetLot?: string) => {
    if (!activeProject) return;
    setInspectorTab('live');
    try {
      await api.triggerPlan(activeProject.id, targetLot, true);
    } catch (err) {
      showError(err instanceof Error ? err.message : '启动规划失败');
    }
  };

  const handleStartRun = async (recheckOnly: boolean) => {
    if (!activeProject) return;
    setInspectorTab('live');
    try {
      await api.startRun(activeProject.id, recheckOnly);
    } catch (err) {
      showError(err instanceof Error ? err.message : '启动失败');
    }
  };

  const handleCancelTask = async () => {
    if (!activeProject) return;
    try {
      const res = await api.cancelTask(activeProject.id);
      if (res.project) {
        setActiveProject((prev) => (prev && prev.id === res.project.id ? res.project : prev));
      }
      refreshProjectList();
    } catch (err) {
      showError(err instanceof Error ? err.message : '停止失败');
    }
  };

  const handleToggleItem = async (itemId: string, enabled: boolean) => {
    if (!activeProject) return;
    const pid = activeProject.id;
    try {
      const res = await api.toggleItem(pid, itemId, enabled);
      setActiveProject((prev) =>
        prev && prev.id === pid
          ? {
              ...prev,
              checklist: prev.checklist.map((i) => (i.item_id === itemId ? res.item : i)),
            }
          : prev,
      );
    } catch (err) {
      showError(err instanceof Error ? err.message : '更新失败');
    }
  };

  const useSplitPane = isSnapshot && wideSplitViewport;

  const handleInspectEvidence = (
    item: ChecklistItem | null,
    sectionId?: string,
    finding?: DeterministicFinding | null,
  ) => {
    setSelectedCriterion(null);
    setSelectedItem(item);
    setSelectedFinding(finding ?? null);
    setSelectedSectionId(
      sectionId || item?.matched_sections[0]?.section_id || finding?.section_id || null,
    );
    if (!useSplitPane) {
      setInspectorTab('evidence');
    }
  };

  const handleInspectCriterion = (criterion: ScoringCriterionItem, sectionId?: string) => {
    setSelectedItem(null);
    setSelectedFinding(null);
    setSelectedCriterion(criterion);
    setSelectedSectionId(sectionId || criterion.matched_sections[0]?.section_id || null);
    if (!useSplitPane) {
      setInspectorTab('evidence');
    }
  };

  const handleClearCache = async () => {
    const res = await api.clearCache();
    setCacheMb(res.storage.cache_mb);
  };

  const handleExportHtml = async () => {
    if (!activeProject || exportingHtml) return;
    setExportingHtml(true);
    try {
      await api.exportReportHtml(activeProject.id, activeProject.name);
    } catch (err) {
      showError(err instanceof Error ? err.message : '导出失败');
    } finally {
      setExportingHtml(false);
    }
  };

  const handleSetupComplete = async (nextSettings: AppSettings, nextStatus: SetupStatus) => {
    setSetupPayload((prev) =>
      prev
        ? { ...prev, settings: nextSettings, setupStatus: nextStatus }
        : prev,
    );
    if (nextStatus.is_configured && !workbenchReady) {
      await bootstrapWorkbench();
    }
  };

  const handleSettingsSaved = (nextSettings: AppSettings, nextStatus: SetupStatus) => {
    setSetupPayload((prev) =>
      prev
        ? { ...prev, settings: nextSettings, setupStatus: nextStatus }
        : prev,
    );
    if (!nextStatus.is_configured) {
      setSettingsOpen(false);
    }
  };

  const isRunning =
    activeProject?.telemetry.stage === 'inspecting' ||
    activeProject?.telemetry.stage === 'planning' ||
    activeProject?.telemetry.stage === 'assembling_report';

  if (!isSnapshot && !setupChecked) {
    return (
      <div className="w-screen h-screen flex items-center justify-center bg-[#F4F4F6] dark:bg-[#161618] text-[#6E6E73] dark:text-[#98989D]">
        <div className="flex items-center gap-2 text-[12.5px]">
          <Loader2 className="w-4 h-4 animate-spin text-[#007AFF] dark:text-[#0A84FF]" />
          <span>正在加载配置…</span>
        </div>
      </div>
    );
  }

  if (!isSnapshot && setupChecked && !setupPayload) {
    return (
      <div className="w-screen h-screen flex flex-col items-center justify-center gap-3 bg-[#F4F4F6] dark:bg-[#161618] text-[#1D1D1F] dark:text-[#F5F5F7] p-4">
        <div className="text-[13px] font-medium text-[#DC2626] dark:text-[#FF6961]">
          {setupError || '初始化配置加载失败'}
        </div>
        <button
          type="button"
          onClick={loadInitialSetup}
          className="h-[30px] px-4 rounded-[7px] macos-btn-primary text-[12px] font-medium"
        >
          重试连接
        </button>
      </div>
    );
  }

  if (!isSnapshot && setupPayload && !setupPayload.setupStatus?.is_configured) {
    return (
      <SetupGate
        initialSettings={setupPayload.settings}
        initialStatus={setupPayload.setupStatus}
        presets={setupPayload.presets}
        roles={setupPayload.roles}
        themeMode={themeMode}
        onChangeThemeMode={setThemeMode}
        onComplete={handleSetupComplete}
      />
    );
  }

  return (
    <div className="w-screen h-screen flex flex-col bg-[#F4F4F6] dark:bg-[#161618] text-[#1D1D1F] dark:text-[#F5F5F7] overflow-hidden transition-colors duration-150 print-flow">
      <TopToolbar
        sidebarOpen={sidebarOpen}
        onToggleSidebar={() => setSidebarOpen((v) => !v)}
        project={activeProject}
        telemetry={activeProject?.telemetry || null}
        resolvedTheme={resolvedTheme}
        onToggleTheme={toggleLightDark}
        onOpenSettings={() => setSettingsOpen(true)}
        onCancelTask={handleCancelTask}
        readOnly={isSnapshot}
        exportingHtml={exportingHtml}
        onExportHtml={handleExportHtml}
      />

      <main className="relative flex-1 flex min-h-0 overflow-hidden">
        {!isSnapshot && sidebarOpen && (
          <Sidebar
            projects={projects}
            activeId={activeProject?.id || null}
            onSelect={(id) => {
              selectProject(id);
              if (window.innerWidth < 920) setSidebarOpen(false);
            }}
            onCreate={() => {
              handleCreateProject();
              if (window.innerWidth < 920) setSidebarOpen(false);
            }}
            onDelete={handleDeleteProject}
            cacheMb={cacheMb}
            onClearCache={handleClearCache}
          />
        )}

        {activeProject &&
          (isSnapshot ? (
            <>
              {sidebarOpen && (
                <div
                  onClick={() => setSidebarOpen(false)}
                  className="absolute inset-0 bg-black/25 dark:bg-black/50 z-20 print-hidden"
                />
              )}
              {sidebarOpen && (
                <MasterChatPane
                  key={activeProject.id}
                  project={activeProject}
                  samples={[]}
                  uploadingRole={null}
                  uploadPct={0}
                  sendingChat={false}
                  onUploadFile={() => {}}
                  onUploadScoringFile={() => {}}
                  onDeleteScoringFile={() => {}}
                  onMountSample={() => {}}
                  onSendMessage={() => {}}
                  onTriggerPlan={() => {}}
                  onStartRun={() => {}}
                  onCancelTask={() => {}}
                  onSwitchInspectorTab={(tab) => {
                    if (!(useSplitPane && tab === 'evidence')) {
                      setInspectorTab(tab);
                    }
                    setSidebarOpen(false);
                  }}
                  onCloseDrawer={() => setSidebarOpen(false)}
                  readOnly
                  exportedAt={snapshot?.exported_at}
                  className="absolute inset-y-0 left-0 z-30 w-[min(90vw,420px)] shadow-2xl"
                />
              )}
              <InspectorPane
                projectId={activeProject.id}
                exportedAt={snapshot?.exported_at}
                activeTab={inspectorTab}
                onChangeTab={setInspectorTab}
                checklist={activeProject.checklist}
                scoringPlan={activeProject.scoring_plan ?? null}
                report={activeProject.report}
                deterministicFindings={detFindings}
                outline={outline}
                isRunning={false}
                selectedItem={selectedItem}
                selectedCriterion={selectedCriterion}
                selectedFinding={selectedFinding}
                selectedSectionId={selectedSectionId}
                onToggleItem={() => {}}
                onInspectEvidence={handleInspectEvidence}
                onInspectCriterion={handleInspectCriterion}
                onSelectSectionId={setSelectedSectionId}
                readOnly
                fullWidth
                splitPane={useSplitPane}
              />
            </>
          ) : (
            <>
              <MasterChatPane
                key={activeProject.id}
                project={activeProject}
                samples={samples}
                uploadingRole={uploadingRole}
                uploadPct={uploadPct}
                sendingChat={sendingChat}
                onUploadFile={handleUploadFile}
                onUploadScoringFile={handleUploadScoringFile}
                onDeleteScoringFile={handleDeleteScoringFile}
                onMountSample={handleMountSample}
                onSendMessage={handleSendMessage}
                onTriggerPlan={handleTriggerPlan}
                onStartRun={handleStartRun}
                onCancelTask={handleCancelTask}
                onSwitchInspectorTab={setInspectorTab}
                exportingHtml={exportingHtml}
                onExportHtml={handleExportHtml}
              />

              <InspectorPane
                projectId={activeProject.id}
                activeTab={inspectorTab}
                onChangeTab={setInspectorTab}
                checklist={activeProject.checklist}
                scoringPlan={activeProject.scoring_plan ?? null}
                report={activeProject.report}
                deterministicFindings={detFindings}
                outline={outline}
                isRunning={Boolean(isRunning)}
                selectedItem={selectedItem}
                selectedCriterion={selectedCriterion}
                selectedFinding={selectedFinding}
                selectedSectionId={selectedSectionId}
                onToggleItem={handleToggleItem}
                onInspectEvidence={handleInspectEvidence}
                onInspectCriterion={handleInspectCriterion}
                onSelectSectionId={setSelectedSectionId}
              />
            </>
          ))}
      </main>

      {toastError && (
        <div
          onClick={() => setToastError(null)}
          className="fixed bottom-5 left-1/2 -translate-x-1/2 z-50 px-3.5 py-2 rounded-full macos-popover text-[12px] font-medium text-[#DC2626] dark:text-[#FF6961] cursor-pointer max-w-[85vw] truncate print-hidden"
        >
          {toastError}
        </div>
      )}

      {!isSnapshot && (
        <SettingsModal
          open={settingsOpen}
          onClose={() => setSettingsOpen(false)}
          themeMode={themeMode}
          onChangeThemeMode={setThemeMode}
          onSettingsSaved={handleSettingsSaved}
        />
      )}
    </div>
  );
};
