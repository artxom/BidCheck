import React, { useState, useEffect, useCallback } from 'react';
import {
  Check,
  Loader2,
  Wifi,
  Plus,
  Eye,
  EyeOff,
  Sun,
  Moon,
  Monitor,
  RefreshCw,
  ArrowRight,
  ArrowLeft,
  Sparkles,
  AlertCircle,
  CheckCircle2,
  ShieldCheck,
} from 'lucide-react';
import { api } from '../api';
import type { ThemeMode } from '../theme';
import type {
  AppSettings,
  ProviderConfig,
  ProviderPreset,
  RemoteModelInfo,
  RoleDefinition,
  RoleRouteConfig,
  SetupStatus,
} from '../types';
import {
  alignRoutesToConfiguredProviders,
  evaluateLocalSetup,
  isProviderConfigured,
  isValidBaseUrl,
  resolveSetupStatus,
} from '../utils/setupHelpers';
import { ModelPicker } from './ModelPicker';

interface SetupGateProps {
  initialSettings: AppSettings;
  initialStatus: SetupStatus;
  presets: ProviderPreset[];
  roles: RoleDefinition[];
  themeMode: ThemeMode;
  onChangeThemeMode: (mode: ThemeMode) => void;
  onComplete: (settings: AppSettings, status: SetupStatus) => void;
}

export const SetupGate: React.FC<SetupGateProps> = ({
  initialSettings,
  initialStatus,
  presets,
  roles,
  themeMode,
  onChangeThemeMode,
  onComplete,
}) => {
  const [step, setStep] = useState<'api' | 'models'>(() =>
    initialStatus.has_api_key && !initialStatus.models_configured ? 'models' : 'api',
  );
  const [settings, setSettings] = useState<AppSettings>(() => initialSettings);
  const [selectedProvId, setSelectedProvId] = useState<string>(() => {
    const firstKeyed = initialSettings.providers.find((p) => isProviderConfigured(p));
    return firstKeyed?.id || initialSettings.providers[0]?.id || 'dashscope';
  });
  const [showKey, setShowKey] = useState(false);

  const [modelsByProv, setModelsByProv] = useState<Record<string, RemoteModelInfo[]>>({});
  const [loadingProv, setLoadingProv] = useState<Record<string, boolean>>({});
  const [provModelErr, setProvModelErr] = useState<Record<string, string>>({});
  const [openPickerRole, setOpenPickerRole] = useState<string | null>(null);

  const [testModel, setTestModel] = useState('');
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<{ ok: boolean; msg: string } | null>(null);
  const [masterTestResult, setMasterTestResult] = useState<{ ok: boolean; msg: string } | null>(
    null,
  );
  const [testingMaster, setTestingMaster] = useState(false);

  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState('');

  const presetMap = new Map(presets.map((p) => [p.id, p]));
  const evaluation = evaluateLocalSetup(settings, roles);

  const loadModelsForProvider = useCallback(
    async (prov: ProviderConfig, forceRefresh = false): Promise<RemoteModelInfo[]> => {
      if (!isProviderConfigured(prov)) return [];
      const base = prov.base_url.trim();
      const key = prov.api_key.trim();

      setLoadingProv((prev) => ({ ...prev, [prov.id]: true }));
      setProvModelErr((prev) => ({ ...prev, [prov.id]: '' }));
      try {
        const res = await api.fetchModels({
          provider_id: prov.id,
          base_url: base,
          api_key: key,
          force_refresh: forceRefresh,
        });
        setModelsByProv((prev) => ({ ...prev, [prov.id]: res.models }));
        return res.models;
      } catch (err) {
        setProvModelErr((prev) => ({
          ...prev,
          [prov.id]: err instanceof Error ? err.message : '拉取失败',
        }));
        return [];
      } finally {
        setLoadingProv((prev) => ({ ...prev, [prov.id]: false }));
      }
    },
    [],
  );

  // Auto-fetch models for any already-keyed provider on mount or step switch
  useEffect(() => {
    for (const p of settings.providers) {
      if (
        isProviderConfigured(p) &&
        !modelsByProv[p.id] &&
        !loadingProv[p.id] &&
        !provModelErr[p.id]
      ) {
        loadModelsForProvider(p);
      }
    }
  }, [step, settings.providers, modelsByProv, loadingProv, provModelErr, loadModelsForProvider]);

  const activeProv =
    settings.providers.find((p) => p.id === selectedProvId) || settings.providers[0];
  const activeModels = activeProv ? modelsByProv[activeProv.id] || [] : [];
  const activePreset = activeProv ? presetMap.get(activeProv.id) : undefined;
  const activeModelLoading = activeProv ? Boolean(loadingProv[activeProv.id]) : false;
  const activeModelErr = activeProv ? provModelErr[activeProv.id] || '' : '';

  const updateProvider = (patch: Partial<ProviderConfig>) => {
    if (!activeProv) return;
    setSettings((prev) => ({
      ...prev,
      providers: prev.providers.map((p) => (p.id === activeProv.id ? { ...p, ...patch } : p)),
    }));
    setTestResult(null);
    setSubmitError('');
  };

  const handleSelectProvider = (prov: ProviderConfig) => {
    setSelectedProvId(prov.id);
    setTestResult(null);
    setTestModel('');
    if (isProviderConfigured(prov) && !modelsByProv[prov.id] && !loadingProv[prov.id]) {
      loadModelsForProvider(prov);
    }
  };

  const addCustomProvider = () => {
    const newId = `custom_${Date.now().toString(36).slice(-4)}`;
    const newProv: ProviderConfig = {
      id: newId,
      name: '自定义网关',
      base_url: 'https://api.openai.com/v1',
      api_key: '',
      currency: 'CNY',
      enabled: true,
    };
    setSettings((prev) => ({ ...prev, providers: [...prev.providers, newProv] }));
    setSelectedProvId(newId);
    setTestModel('');
    setTestResult(null);
  };

  const updateRoute = (roleKey: string, patch: Partial<RoleRouteConfig>) => {
    setSettings((prev) => {
      const cur = prev.routes[roleKey];
      if (!cur) return prev;
      return {
        ...prev,
        routes: {
          ...prev.routes,
          [roleKey]: { ...cur, ...patch },
        },
      };
    });
    setMasterTestResult(null);
    setSubmitError('');
  };

  const effectiveTestModel =
    (activeModels.length > 0 && activeModels.some((m) => m.id === testModel)
      ? testModel
      : activeModels[0]?.id) ||
    testModel.trim() ||
    activePreset?.suggested_models[0]?.id ||
    '';

  const handleTestActiveProvider = async () => {
    if (!activeProv || !isProviderConfigured(activeProv) || !effectiveTestModel) return;
    setTesting(true);
    setTestResult(null);
    try {
      const res = await api.testConnection(
        activeProv.base_url,
        activeProv.api_key,
        effectiveTestModel,
      );
      setTestResult({ ok: true, msg: `连通正常 · ${res.latency_ms}ms (${res.model})` });
    } catch (err) {
      setTestResult({ ok: false, msg: err instanceof Error ? err.message : '连接失败' });
    } finally {
      setTesting(false);
    }
  };

  const handleGoToModelStep = () => {
    if (!evaluation.hasApiKey) return;
    const preferredId = isProviderConfigured(activeProv)
      ? activeProv.id
      : evaluation.configuredProviders[0].id;
    setSettings((prev) =>
      alignRoutesToConfiguredProviders(prev, preferredId, modelsByProv, presets, false),
    );
    setOpenPickerRole(null);
    setSubmitError('');
    setMasterTestResult(null);
    setStep('models');
  };

  const handleRecommendAll = () => {
    if (!evaluation.hasApiKey) return;
    const preferredId = isProviderConfigured(activeProv)
      ? activeProv.id
      : evaluation.configuredProviders[0].id;
    setSettings((prev) =>
      alignRoutesToConfiguredProviders(prev, preferredId, modelsByProv, presets, true),
    );
    setMasterTestResult(null);
    setSubmitError('');
  };

  const handleSyncMasterToTextRoles = () => {
    const master = settings.routes.master;
    if (!master || !master.model.trim()) return;
    setSettings((prev) => {
      const m = prev.routes.master;
      if (!m) return prev;
      return {
        ...prev,
        routes: {
          ...prev.routes,
          text_worker: {
            ...prev.routes.text_worker,
            provider_id: m.provider_id,
            model: m.model,
            input_price_per_m: m.input_price_per_m,
            output_price_per_m: m.output_price_per_m,
          },
          report_assembler: {
            ...prev.routes.report_assembler,
            provider_id: m.provider_id,
            model: m.model,
            input_price_per_m: m.input_price_per_m,
            output_price_per_m: m.output_price_per_m,
          },
        },
      };
    });
    setSubmitError('');
  };

  const handleTestMasterRoute = async () => {
    const masterRoute = settings.routes.master;
    const masterProv = settings.providers.find((p) => p.id === masterRoute?.provider_id);
    if (!masterRoute || !masterRoute.model.trim() || !isProviderConfigured(masterProv)) return;
    setTestingMaster(true);
    setMasterTestResult(null);
    try {
      const res = await api.testConnection(
        masterProv!.base_url,
        masterProv!.api_key,
        masterRoute.model.trim(),
      );
      setMasterTestResult({ ok: true, msg: `主控连通 · ${res.latency_ms}ms` });
    } catch (err) {
      setMasterTestResult({
        ok: false,
        msg: err instanceof Error ? err.message : '主控连接失败',
      });
    } finally {
      setTestingMaster(false);
    }
  };

  const handleCompleteSetup = async () => {
    if (!evaluation.canComplete || submitting) return;
    setSubmitting(true);
    setSubmitError('');
    try {
      const res = await api.completeSetup(settings);
      const nextStatus = resolveSetupStatus(res.setup_status, res.settings, roles);
      onComplete(res.settings, nextStatus);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '保存配置失败';
      setSubmitError(
        msg.includes('Not Found') ? '本地后端版本较旧，请重启 ./run.sh 后重试' : msg,
      );
    } finally {
      setSubmitting(false);
    }
  };

  const appearanceOptions: { mode: ThemeMode; label: string; icon: React.ReactNode }[] = [
    { mode: 'light', label: '浅色', icon: <Sun className="w-3 h-3" /> },
    { mode: 'dark', label: '深色', icon: <Moon className="w-3 h-3" /> },
    { mode: 'system', label: '自动', icon: <Monitor className="w-3 h-3" /> },
  ];

  const activeUrlInvalid = Boolean(
    activeProv && activeProv.base_url.trim() && !isValidBaseUrl(activeProv.base_url),
  );
  const activeVisionCount = activeModels.filter((m) => m.vision).length;

  return (
    <div
      data-testid="setup-gate"
      className="w-screen h-screen flex flex-col bg-[#F4F4F6] dark:bg-[#161618] text-[#1D1D1F] dark:text-[#F5F5F7] overflow-hidden transition-colors duration-150"
    >
      {/* Top Bar */}
      <header className="h-[48px] shrink-0 macos-toolbar px-4 flex items-center justify-between gap-3 z-20">
        <div className="flex items-center gap-2 min-w-0">
          <div className="w-6 h-6 rounded-[6px] bg-gradient-to-b from-[#1E88FF] to-[#007AFF] flex items-center justify-center shadow-xs shrink-0">
            <ShieldCheck className="w-3.5 h-3.5 text-white" />
          </div>
          <span className="text-[13px] font-semibold tracking-tight truncate">标书智检</span>
          <span className="hidden sm:inline-flex px-1.5 py-[1px] rounded-[5px] bg-black/[0.05] dark:bg-white/[0.08] text-[10.5px] font-medium text-[#6E6E73] dark:text-[#98989D]">
            初始化配置
          </span>
        </div>

        {/* 2-Step Switcher */}
        <div className="macos-segmented p-[2px] rounded-[8px] flex items-center gap-0.5 shrink-0">
          <button
            type="button"
            data-testid="setup-step-api"
            onClick={() => {
              setStep('api');
              setOpenPickerRole(null);
            }}
            className={`h-[26px] px-3 rounded-[6px] text-[12px] font-medium flex items-center gap-1.5 transition-all ${
              step === 'api'
                ? 'macos-segmented-active text-[#1D1D1F] dark:text-[#F5F5F7]'
                : 'text-[#6E6E73] dark:text-[#98989D]'
            }`}
          >
            <span
              className={`w-4 h-4 rounded-full text-[10px] font-semibold flex items-center justify-center ${
                evaluation.hasApiKey
                  ? 'bg-[#34C759] dark:bg-[#30D158] text-white'
                  : step === 'api'
                    ? 'bg-[#007AFF] dark:bg-[#0A84FF] text-white'
                    : 'bg-black/[0.1] dark:bg-white/[0.14] text-[#6E6E73] dark:text-[#AEAEB2]'
              }`}
            >
              {evaluation.hasApiKey ? <Check className="w-2.5 h-2.5" /> : '1'}
            </span>
            <span>配置 API</span>
          </button>

          <button
            type="button"
            data-testid="setup-step-models"
            disabled={!evaluation.hasApiKey}
            onClick={handleGoToModelStep}
            className={`h-[26px] px-3 rounded-[6px] text-[12px] font-medium flex items-center gap-1.5 transition-all disabled:opacity-40 ${
              step === 'models'
                ? 'macos-segmented-active text-[#1D1D1F] dark:text-[#F5F5F7]'
                : 'text-[#6E6E73] dark:text-[#98989D]'
            }`}
          >
            <span
              className={`w-4 h-4 rounded-full text-[10px] font-semibold flex items-center justify-center ${
                evaluation.canComplete
                  ? 'bg-[#34C759] dark:bg-[#30D158] text-white'
                  : step === 'models'
                    ? 'bg-[#007AFF] dark:bg-[#0A84FF] text-white'
                    : 'bg-black/[0.1] dark:bg-white/[0.14] text-[#6E6E73] dark:text-[#AEAEB2]'
              }`}
            >
              {evaluation.canComplete ? <Check className="w-2.5 h-2.5" /> : '2'}
            </span>
            <span>选择模型</span>
          </button>
        </div>

        {/* Appearance Switcher */}
        <div className="macos-segmented p-[2px] rounded-[7px] hidden sm:flex items-center gap-0.5 shrink-0">
          {appearanceOptions.map((opt) => {
            const active = themeMode === opt.mode;
            return (
              <button
                key={opt.mode}
                type="button"
                onClick={() => onChangeThemeMode(opt.mode)}
                className={`h-[24px] px-2 rounded-[5px] text-[11px] font-medium flex items-center gap-1 transition-all ${
                  active
                    ? 'macos-segmented-active text-[#1D1D1F] dark:text-[#F5F5F7]'
                    : 'text-[#6E6E73] dark:text-[#98989D]'
                }`}
              >
                {opt.icon}
                <span>{opt.label}</span>
              </button>
            );
          })}
        </div>
      </header>

      {/* Main Centered Onboarding Card */}
      <main className="flex-1 min-h-0 flex items-center justify-center p-3 sm:p-5 overflow-hidden">
        <div className="w-[820px] max-w-full h-[616px] max-h-full rounded-[16px] macos-card flex flex-col overflow-hidden">
          {/* Card Header */}
          <div className="px-5 py-3.5 bg-white/80 dark:bg-[#1E1E22]/90 border-b border-black/[0.07] dark:border-white/[0.08] flex items-center justify-between gap-3 shrink-0">
            <div className="min-w-0">
              <h1 className="text-[14.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] truncate">
                {step === 'api' ? '第一步：配置大模型 API' : '第二步：选择各角色模型'}
              </h1>
              <p className="text-[11.5px] text-[#8E8E93] mt-0.5 truncate">
                {step === 'api'
                  ? '填写您的供应商 API Key 并拉取模型列表，配置仅存于本机'
                  : '确认主控规划、文本核查、视觉验图与报告总装模型后进入工作台'}
              </p>
            </div>

            {step === 'api' ? (
              <span
                className={`px-2.5 py-1 rounded-full text-[11px] font-medium shrink-0 flex items-center gap-1.5 ${
                  evaluation.hasApiKey
                    ? 'bg-[#34C759]/12 dark:bg-[#30D158]/18 text-[#15803D] dark:text-[#30D158]'
                    : 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#B45309] dark:text-[#FF9F0A]'
                }`}
              >
                <span
                  className={`w-1.5 h-1.5 rounded-full ${
                    evaluation.hasApiKey
                      ? 'bg-[#34C759] dark:bg-[#30D158]'
                      : 'bg-[#FF9500] dark:bg-[#FF9F0A]'
                  }`}
                />
                <span>
                  {evaluation.hasApiKey
                    ? `已配置 ${evaluation.configuredProviders.length} 家`
                    : '待填写 API'}
                </span>
              </span>
            ) : (
              <span
                className={`px-2.5 py-1 rounded-full text-[11px] font-medium shrink-0 flex items-center gap-1.5 ${
                  evaluation.canComplete
                    ? 'bg-[#34C759]/12 dark:bg-[#30D158]/18 text-[#15803D] dark:text-[#30D158]'
                    : 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#B45309] dark:text-[#FF9F0A]'
                }`}
              >
                <span
                  className={`w-1.5 h-1.5 rounded-full ${
                    evaluation.canComplete
                      ? 'bg-[#34C759] dark:bg-[#30D158]'
                      : 'bg-[#FF9500] dark:bg-[#FF9F0A]'
                  }`}
                />
                <span>
                  {evaluation.canComplete
                    ? '配置已就绪'
                    : `待完善 ${evaluation.missingRoles.length} 项`}
                </span>
              </span>
            )}
          </div>

          {/* Card Body */}
          {step === 'api' ? (
            <div className="flex-1 flex min-h-0">
              {/* Left Provider List */}
              <div className="w-[156px] sm:w-[216px] shrink-0 macos-sidebar p-2 flex flex-col">
                <div className="flex-1 overflow-y-auto space-y-0.5">
                  {settings.providers.map((p) => {
                    const active = p.id === activeProv?.id;
                    const configured = isProviderConfigured(p);
                    return (
                      <button
                        key={p.id}
                        type="button"
                        data-testid={`setup-provider-${p.id}`}
                        onClick={() => handleSelectProvider(p)}
                        className={`w-full text-left px-2.5 py-[7px] rounded-[7px] text-[12px] flex items-center justify-between gap-2 transition-all ${
                          active
                            ? 'macos-sidebar-active font-medium'
                            : 'text-[#1D1D1F] dark:text-[#E5E5EA] hover:bg-black/[0.045] dark:hover:bg-white/[0.06]'
                        }`}
                      >
                        <span className="truncate">{p.name}</span>
                        <span
                          className={`w-2 h-2 rounded-full shrink-0 ${
                            configured
                              ? active
                                ? 'bg-white'
                                : 'bg-[#34C759] dark:bg-[#30D158]'
                              : 'bg-black/[0.14] dark:bg-white/[0.16]'
                          }`}
                        />
                      </button>
                    );
                  })}
                </div>

                <button
                  type="button"
                  onClick={addCustomProvider}
                  className="mt-2 h-[28px] rounded-[6px] macos-btn-secondary text-[11.5px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] flex items-center justify-center gap-1"
                >
                  <Plus className="w-3.5 h-3.5" />
                  <span>添加自定义网关</span>
                </button>
              </div>

              {/* Right Provider Form */}
              {activeProv && (
                <div className="flex-1 min-w-0 p-5 bg-white dark:bg-[#1E1E22] overflow-y-auto space-y-4">
                  <div>
                    <label className="block text-[11px] font-medium text-[#8E8E93] mb-1">
                      供应商名称
                    </label>
                    <input
                      value={activeProv.name}
                      onChange={(e) => updateProvider({ name: e.target.value })}
                      className="w-full h-[33px] px-3 rounded-[7px] macos-input outline-none text-[12.5px] text-[#1D1D1F] dark:text-[#F5F5F7]"
                    />
                  </div>

                  <div>
                    <label className="block text-[11px] font-medium text-[#8E8E93] mb-1">
                      API Base URL（OpenAI 兼容地址）
                    </label>
                    <input
                      data-testid="setup-base-url-input"
                      value={activeProv.base_url}
                      onChange={(e) => updateProvider({ base_url: e.target.value })}
                      onBlur={() => {
                        if (isProviderConfigured(activeProv)) {
                          loadModelsForProvider(activeProv, true);
                        }
                      }}
                      placeholder="https://api.deepseek.com/v1"
                      className="w-full h-[33px] px-3 rounded-[7px] macos-input outline-none text-[12.5px] text-[#1D1D1F] dark:text-[#F5F5F7] font-mono"
                    />
                    {activeUrlInvalid && (
                      <div className="mt-1 text-[11px] text-[#DC2626] dark:text-[#FF6961]">
                        地址需以 http:// 或 https:// 开头
                      </div>
                    )}
                  </div>

                  <div>
                    <label className="block text-[11px] font-medium text-[#8E8E93] mb-1">
                      API Key
                    </label>
                    <div className="relative">
                      <input
                        data-testid="setup-api-key-input"
                        autoFocus
                        type={showKey ? 'text' : 'password'}
                        value={activeProv.api_key}
                        onChange={(e) => updateProvider({ api_key: e.target.value })}
                        onBlur={() => {
                          if (isProviderConfigured(activeProv)) {
                            loadModelsForProvider(activeProv, true);
                          }
                        }}
                        placeholder="输入您的 API Key (sk-...)"
                        className="w-full h-[33px] pl-3 pr-9 rounded-[7px] macos-input outline-none text-[12.5px] text-[#1D1D1F] dark:text-[#F5F5F7] font-mono"
                      />
                      <button
                        type="button"
                        onClick={() => setShowKey((v) => !v)}
                        title={showKey ? '隐藏密钥' : '显示密钥'}
                        className="absolute right-2.5 top-1/2 -translate-y-1/2 text-[#8E8E93] hover:text-[#1D1D1F] dark:hover:text-[#F5F5F7]"
                      >
                        {showKey ? (
                          <EyeOff className="w-3.5 h-3.5" />
                        ) : (
                          <Eye className="w-3.5 h-3.5" />
                        )}
                      </button>
                    </div>
                  </div>

                  {/* Live Model Sync & Connectivity Test */}
                  <div className="pt-3 border-t border-black/[0.06] dark:border-white/[0.07] space-y-2.5">
                    <div className="text-[11px] font-medium text-[#8E8E93]">模型拉取与连通性测试</div>
                    <div className="flex items-center gap-2">
                      {activeModels.length > 0 ? (
                        <select
                          value={effectiveTestModel}
                          onChange={(e) => setTestModel(e.target.value)}
                          className="flex-1 min-w-0 h-[31px] px-2.5 rounded-[6px] macos-input macos-select text-[12px] text-[#1D1D1F] dark:text-[#F5F5F7] font-mono outline-none"
                        >
                          {activeModels.map((m) => (
                            <option key={m.id} value={m.id}>
                              {m.id}
                              {m.vision ? ' [VL]' : ''}
                            </option>
                          ))}
                        </select>
                      ) : (
                        <input
                          value={testModel}
                          onChange={(e) => setTestModel(e.target.value)}
                          placeholder={activePreset?.suggested_models[0]?.id || '测试模型 ID'}
                          className="flex-1 min-w-0 h-[31px] px-2.5 rounded-[6px] macos-input text-[12px] text-[#1D1D1F] dark:text-[#F5F5F7] font-mono outline-none"
                        />
                      )}

                      <button
                        type="button"
                        disabled={activeModelLoading || !isProviderConfigured(activeProv)}
                        onClick={() => loadModelsForProvider(activeProv, true)}
                        className="h-[31px] px-2.5 rounded-[6px] macos-btn-secondary disabled:opacity-45 text-[12px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] flex items-center gap-1 shrink-0"
                      >
                        <RefreshCw
                          className={`w-3.5 h-3.5 text-[#515154] dark:text-[#AEAEB2] ${
                            activeModelLoading ? 'animate-spin' : ''
                          }`}
                        />
                        <span>拉取模型</span>
                      </button>

                      <button
                        type="button"
                        disabled={
                          testing || !isProviderConfigured(activeProv) || !effectiveTestModel
                        }
                        onClick={handleTestActiveProvider}
                        className="h-[31px] px-3 rounded-[6px] macos-btn-secondary disabled:opacity-45 text-[12px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] flex items-center gap-1.5 shrink-0"
                      >
                        {testing ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin text-[#007AFF] dark:text-[#0A84FF]" />
                        ) : (
                          <Wifi className="w-3.5 h-3.5 text-[#007AFF] dark:text-[#409CFF]" />
                        )}
                        <span>测试连接</span>
                      </button>
                    </div>

                    {activeModelLoading && (
                      <div className="text-[11px] text-[#8E8E93] flex items-center gap-1.5">
                        <Loader2 className="w-3 h-3 animate-spin" />
                        <span>正在拉取可用模型列表…</span>
                      </div>
                    )}
                    {!activeModelLoading && activeModelErr && (
                      <div className="text-[11px] text-[#DC2626] dark:text-[#FF6961] break-words">
                        拉取模型提示：{activeModelErr}（可在下一步手动输入模型 ID）
                      </div>
                    )}
                    {!activeModelLoading && !activeModelErr && activeModels.length > 0 && (
                      <div className="text-[11px] text-[#15803D] dark:text-[#30D158] tabular-nums">
                        已同步 {activeModels.length} 个可用模型
                        {activeVisionCount > 0 ? `（含 ${activeVisionCount} 个视觉模型 VL）` : ''}
                      </div>
                    )}

                    {testResult && (
                      <div
                        className={`text-[11.5px] px-2.5 py-1.5 rounded-[6px] ${
                          testResult.ok
                            ? 'bg-[#34C759]/12 dark:bg-[#30D158]/18 text-[#15803D] dark:text-[#30D158]'
                            : 'bg-[#FF3B30]/12 dark:bg-[#FF453A]/18 text-[#DC2626] dark:text-[#FF6961]'
                        }`}
                      >
                        {testResult.msg}
                      </div>
                    )}
                  </div>
                </div>
              )}
            </div>
          ) : (
            /* Step 2: 4-Role Model Selection */
            <div className="flex-1 min-h-0 overflow-y-auto p-3.5 space-y-2 bg-[#FAFAFC] dark:bg-[#18181B]">
              {/* Top Helper Bar */}
              <div className="flex items-center justify-between gap-2 flex-wrap px-0.5">
                <div className="flex items-center gap-1.5 flex-wrap min-w-0">
                  <span className="text-[11px] text-[#8E8E93]">可用供应商：</span>
                  {evaluation.configuredProviders.map((p) => (
                    <span
                      key={p.id}
                      className="px-2 py-0.5 rounded-[5px] bg-[#007AFF]/10 dark:bg-[#0A84FF]/18 text-[#007AFF] dark:text-[#409CFF] text-[11px] font-medium"
                    >
                      {p.name}
                    </span>
                  ))}
                </div>
                <div className="flex items-center gap-1.5 shrink-0">
                  {settings.routes.master?.model.trim() && (
                    <button
                      type="button"
                      onClick={handleSyncMasterToTextRoles}
                      className="h-[26px] px-2.5 rounded-[6px] macos-btn-secondary text-[11.5px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] shrink-0"
                    >
                      主控同步至文本/报告
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={handleRecommendAll}
                    className="h-[26px] px-2.5 rounded-[6px] macos-btn-secondary text-[11.5px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] flex items-center gap-1 shrink-0"
                  >
                    <Sparkles className="w-3 h-3 text-[#007AFF] dark:text-[#409CFF]" />
                    <span>按推荐填充</span>
                  </button>
                </div>
              </div>

              {roles.map((rDef, roleIdx) => {
                const route = settings.routes[rDef.role];
                if (!route) return null;
                const prov = settings.providers.find((p) => p.id === route.provider_id);
                const provModels = modelsByProv[route.provider_id] || [];
                const provPreset = presetMap.get(route.provider_id);
                const isPickerOpen = openPickerRole === rDef.role;
                const readiness = evaluation.roleReadiness[rDef.role];
                const isVision = rDef.role === 'vision_worker';
                const provHasVision =
                  provModels.some((m) => m.vision) ||
                  (provModels.length === 0 &&
                    Boolean(provPreset?.suggested_models.some((m) => m.vision)));

                return (
                  <div
                    key={rDef.role}
                    className={`relative rounded-[10px] macos-card px-3.5 py-2.5 space-y-2 ${
                      isPickerOpen ? 'z-30' : 'z-0'
                    } ${isVision && !route.enabled ? 'opacity-70' : ''}`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="text-[12.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] truncate">
                          {rDef.label}
                        </span>
                        <span className="hidden sm:inline text-[11px] text-[#8E8E93] truncate">
                          {rDef.desc}
                        </span>

                        {readiness && (
                          <span
                            className={`px-1.5 py-[1px] rounded-[4px] text-[10px] font-medium shrink-0 ${
                              !readiness.enabled && readiness.optional
                                ? 'bg-black/[0.06] dark:bg-white/[0.08] text-[#6E6E73] dark:text-[#98989D]'
                                : readiness.ready
                                  ? 'bg-[#34C759]/12 dark:bg-[#30D158]/18 text-[#15803D] dark:text-[#30D158]'
                                  : 'bg-[#FF9500]/14 dark:bg-[#FF9F0A]/18 text-[#B45309] dark:text-[#FF9F0A]'
                            }`}
                          >
                            {readiness.reason}
                          </span>
                        )}
                      </div>

                      {isVision && (
                        <div className="flex items-center gap-2.5 shrink-0">
                          {route.enabled && !provHasVision && !route.model.trim() && (
                            <span className="hidden md:inline text-[10.5px] text-[#8E8E93]">
                              无视觉模型可先关闭
                            </span>
                          )}
                          <button
                            type="button"
                            data-testid="setup-toggle-vision"
                            onClick={() => updateRoute(rDef.role, { enabled: !route.enabled })}
                            className="flex items-center gap-1.5 text-[11.5px] text-[#6E6E73] dark:text-[#98989D]"
                          >
                            <span>启用</span>
                            <span
                              className={`w-[30px] h-[17px] rounded-full p-[2px] transition-colors flex items-center ${
                                route.enabled
                                  ? 'bg-[#34C759] dark:bg-[#30D158] justify-end'
                                  : 'bg-black/[0.15] dark:bg-white/[0.18] justify-start'
                              }`}
                            >
                              <span className="w-[13px] h-[13px] rounded-full bg-white shadow-xs" />
                            </span>
                          </button>
                        </div>
                      )}
                    </div>

                    {(!isVision || route.enabled) && (
                      <div className="grid grid-cols-2 sm:grid-cols-12 gap-2 items-center">
                        <div className="col-span-1 sm:col-span-3">
                          <label className="block text-[10.5px] text-[#8E8E93] mb-0.5">供应商</label>
                          <select
                            value={route.provider_id}
                            onChange={(e) => {
                              const nextPid = e.target.value;
                              const nextProv = settings.providers.find((p) => p.id === nextPid);
                              const nextModels = modelsByProv[nextPid] || [];
                              const nextPreset = presetMap.get(nextPid);
                              const picked = isVision
                                ? nextModels.find((m) => m.vision)
                                : nextModels[0];
                              const fallbackPreset =
                                !picked && nextModels.length === 0
                                  ? isVision
                                    ? nextPreset?.suggested_models.find((m) => m.vision)
                                    : nextPreset?.suggested_models[0]
                                  : undefined;

                              updateRoute(rDef.role, {
                                provider_id: nextPid,
                                model: picked?.id || fallbackPreset?.id || '',
                                ...(picked &&
                                picked.input_price !== null &&
                                picked.output_price !== null
                                  ? {
                                      input_price_per_m: picked.input_price,
                                      output_price_per_m: picked.output_price,
                                    }
                                  : fallbackPreset
                                    ? {
                                        input_price_per_m: fallbackPreset.input_price,
                                        output_price_per_m: fallbackPreset.output_price,
                                      }
                                    : {}),
                              });

                              if (
                                nextProv &&
                                isProviderConfigured(nextProv) &&
                                !modelsByProv[nextPid] &&
                                !loadingProv[nextPid]
                              ) {
                                loadModelsForProvider(nextProv);
                              }
                            }}
                            className="w-full min-w-0 h-[30px] rounded-[6px] macos-input macos-select pl-2 text-[12px] text-[#1D1D1F] dark:text-[#F5F5F7] outline-none"
                          >
                            {settings.providers.map((p) => (
                              <option key={p.id} value={p.id}>
                                {isProviderConfigured(p) ? p.name : `${p.name}（未填密钥）`}
                              </option>
                            ))}
                          </select>
                        </div>

                        <div className="col-span-1 sm:col-span-4">
                          <ModelPicker
                            roleIndex={roleIdx}
                            provider={prov}
                            currentModel={route.model}
                            models={provModels}
                            suggestedModels={provPreset?.suggested_models}
                            loading={Boolean(loadingProv[route.provider_id])}
                            error={provModelErr[route.provider_id] || ''}
                            isVisionRole={isVision}
                            isOpen={isPickerOpen}
                            onToggleOpen={() =>
                              setOpenPickerRole((cur) => (cur === rDef.role ? null : rDef.role))
                            }
                            onClosePopover={() =>
                              setOpenPickerRole((cur) => (cur === rDef.role ? null : cur))
                            }
                            onRefresh={() => prov && loadModelsForProvider(prov, true)}
                            onSelectModel={(modelId, remoteInfo) => {
                              updateRoute(rDef.role, {
                                model: modelId,
                                ...(remoteInfo &&
                                remoteInfo.input_price !== null &&
                                remoteInfo.output_price !== null
                                  ? {
                                      input_price_per_m: remoteInfo.input_price,
                                      output_price_per_m: remoteInfo.output_price,
                                    }
                                  : {}),
                              });
                            }}
                            onGoConfigureKey={() => {
                              setStep('api');
                              if (prov) handleSelectProvider(prov);
                            }}
                          />
                        </div>

                        <div className="col-span-1 sm:col-span-2">
                          <label className="block text-[10.5px] text-[#8E8E93] mb-0.5">并发</label>
                          <input
                            type="number"
                            min={1}
                            max={20}
                            value={route.concurrency}
                            onChange={(e) =>
                              updateRoute(rDef.role, {
                                concurrency: Math.max(1, Number(e.target.value) || 1),
                              })
                            }
                            className="w-full h-[30px] rounded-[6px] macos-input px-2 text-[12px] text-[#1D1D1F] dark:text-[#F5F5F7] tabular-nums outline-none"
                          />
                        </div>

                        <div className="col-span-1 sm:col-span-3">
                          <label className="block text-[10.5px] text-[#8E8E93] mb-0.5">
                            单价 (¥/M)
                          </label>
                          <div className="flex items-center gap-1.5">
                            <div className="flex-1 h-[30px] rounded-[6px] macos-input px-1.5 flex items-center gap-1">
                              <span className="text-[10px] text-[#8E8E93] shrink-0">入</span>
                              <input
                                type="number"
                                step="0.1"
                                value={route.input_price_per_m}
                                onChange={(e) =>
                                  updateRoute(rDef.role, {
                                    input_price_per_m: Math.max(0, Number(e.target.value) || 0),
                                  })
                                }
                                className="w-full min-w-0 bg-transparent text-[11.5px] text-[#1D1D1F] dark:text-[#F5F5F7] tabular-nums outline-none"
                              />
                            </div>
                            <div className="flex-1 h-[30px] rounded-[6px] macos-input px-1.5 flex items-center gap-1">
                              <span className="text-[10px] text-[#8E8E93] shrink-0">出</span>
                              <input
                                type="number"
                                step="0.1"
                                value={route.output_price_per_m}
                                onChange={(e) =>
                                  updateRoute(rDef.role, {
                                    output_price_per_m: Math.max(0, Number(e.target.value) || 0),
                                  })
                                }
                                className="w-full min-w-0 bg-transparent text-[11.5px] text-[#1D1D1F] dark:text-[#F5F5F7] tabular-nums outline-none"
                              />
                            </div>
                          </div>
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {/* Card Footer */}
          <div className="min-h-[54px] px-5 py-2.5 bg-white/90 dark:bg-[#1E1E22]/90 backdrop-blur-md border-t border-black/[0.08] dark:border-white/[0.08] flex items-center justify-between gap-3 shrink-0">
            {step === 'api' ? (
              <>
                <div className="text-[11.5px] text-[#8E8E93] flex items-center gap-1.5 min-w-0 truncate">
                  {evaluation.hasApiKey ? (
                    <>
                      <CheckCircle2 className="w-3.5 h-3.5 text-[#34C759] dark:text-[#30D158] shrink-0" />
                      <span className="text-[#15803D] dark:text-[#30D158] truncate">
                        已配置：{evaluation.configuredProviders.map((p) => p.name).join('、')}
                      </span>
                    </>
                  ) : (
                    <>
                      <AlertCircle className="w-3.5 h-3.5 text-[#FF9500] dark:text-[#FF9F0A] shrink-0" />
                      <span className="truncate">请至少填写一家供应商的有效 Base URL 与 API Key</span>
                    </>
                  )}
                </div>

                <button
                  type="button"
                  data-testid="setup-next-btn"
                  disabled={!evaluation.hasApiKey}
                  onClick={handleGoToModelStep}
                  className="h-[32px] px-4 rounded-[7px] macos-btn-primary disabled:opacity-45 text-[12px] font-medium flex items-center gap-1.5 shrink-0"
                >
                  <span>下一步：选择模型</span>
                  <ArrowRight className="w-3.5 h-3.5" />
                </button>
              </>
            ) : (
              <>
                <div className="flex items-center gap-2.5 min-w-0 flex-1">
                  <button
                    type="button"
                    onClick={() => {
                      setStep('api');
                      setOpenPickerRole(null);
                    }}
                    className="h-[31px] px-3 rounded-[7px] macos-btn-secondary text-[12px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] flex items-center gap-1 shrink-0"
                  >
                    <ArrowLeft className="w-3.5 h-3.5" />
                    <span>上一步</span>
                  </button>

                  {submitError ? (
                    <span className="text-[11.5px] text-[#DC2626] dark:text-[#FF6961] truncate">
                      {submitError}
                    </span>
                  ) : masterTestResult ? (
                    <span
                      className={`text-[11.5px] truncate ${
                        masterTestResult.ok
                          ? 'text-[#15803D] dark:text-[#30D158]'
                          : 'text-[#DC2626] dark:text-[#FF6961]'
                      }`}
                    >
                      {masterTestResult.msg}
                    </span>
                  ) : !evaluation.canComplete ? (
                    <span className="text-[11.5px] text-[#B45309] dark:text-[#FF9F0A] truncate">
                      待完善：{evaluation.missingRoles.map((r) => r.label.split(' ')[0]).join('、')}
                    </span>
                  ) : (
                    <span className="text-[11.5px] text-[#15803D] dark:text-[#30D158] truncate">
                      全部必填模型已就绪
                    </span>
                  )}
                </div>

                <div className="flex items-center gap-2 shrink-0">
                  <button
                    type="button"
                    disabled={
                      testingMaster || !evaluation.roleReadiness.master?.ready
                    }
                    onClick={handleTestMasterRoute}
                    className="h-[31px] px-3 rounded-[7px] macos-btn-secondary disabled:opacity-45 text-[12px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] flex items-center gap-1.5"
                  >
                    {testingMaster ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin text-[#007AFF] dark:text-[#0A84FF]" />
                    ) : (
                      <Wifi className="w-3.5 h-3.5 text-[#007AFF] dark:text-[#409CFF]" />
                    )}
                    <span className="hidden sm:inline">测试主控</span>
                  </button>

                  <button
                    type="button"
                    data-testid="setup-complete-btn"
                    disabled={!evaluation.canComplete || submitting}
                    onClick={handleCompleteSetup}
                    className="h-[32px] px-4 rounded-[7px] macos-btn-primary disabled:opacity-45 text-[12px] font-medium flex items-center gap-1.5"
                  >
                    {submitting ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    ) : (
                      <Check className="w-3.5 h-3.5" />
                    )}
                    <span>完成配置并进入工作台</span>
                  </button>
                </div>
              </>
            )}
          </div>
        </div>
      </main>
    </div>
  );
};
