import type {
  AppSettings,
  ProviderConfig,
  ProviderPreset,
  RemoteModelInfo,
  RoleDefinition,
  RoleRouteConfig,
  SetupStatus,
} from '../types';

export const REQUIRED_ROLE_KEYS = ['master', 'text_worker', 'report_assembler'] as const;

export function isValidBaseUrl(url: string): boolean {
  const clean = (url || '').trim().toLowerCase();
  return /^https?:\/\/.+/.test(clean);
}

export function isProviderConfigured(provider: ProviderConfig | undefined): boolean {
  if (!provider) return false;
  return Boolean(provider.enabled && isValidBaseUrl(provider.base_url) && provider.api_key.trim());
}

export function getConfiguredProviders(settings: AppSettings): ProviderConfig[] {
  return settings.providers.filter((p) => isProviderConfigured(p));
}

export interface RoleReadiness {
  role: string;
  label: string;
  optional: boolean;
  enabled: boolean;
  ready: boolean;
  reason: string;
}

export interface LocalSetupEvaluation {
  hasApiKey: boolean;
  modelsConfigured: boolean;
  canComplete: boolean;
  configuredProviders: ProviderConfig[];
  missingRoles: RoleReadiness[];
  roleReadiness: Record<string, RoleReadiness>;
}

export function evaluateLocalSetup(
  settings: AppSettings,
  roles: RoleDefinition[],
): LocalSetupEvaluation {
  const configuredProviders = getConfiguredProviders(settings);
  const configuredIds = new Set(configuredProviders.map((p) => p.id));
  const provMap = new Map(settings.providers.map((p) => [p.id, p]));
  const roleLabelMap = new Map(roles.map((r) => [r.role, r.label]));

  const orderedRoleKeys =
    roles.length > 0
      ? roles.map((r) => r.role)
      : ['master', 'text_worker', 'vision_worker', 'report_assembler'];

  const roleReadiness: Record<string, RoleReadiness> = {};
  const missingRoles: RoleReadiness[] = [];

  for (const roleKey of orderedRoleKeys) {
    const label = roleLabelMap.get(roleKey) || roleKey;
    const isOptional = roleKey === 'vision_worker';
    const route = settings.routes[roleKey];
    const enabled = Boolean(route?.enabled);

    if (isOptional && !enabled) {
      roleReadiness[roleKey] = {
        role: roleKey,
        label,
        optional: true,
        enabled: false,
        ready: true,
        reason: '已关闭',
      };
      continue;
    }

    if (!route || (!isOptional && !enabled)) {
      const state: RoleReadiness = {
        role: roleKey,
        label,
        optional: isOptional,
        enabled: false,
        ready: false,
        reason: '未启用',
      };
      roleReadiness[roleKey] = state;
      missingRoles.push(state);
      continue;
    }

    const prov = provMap.get(route.provider_id);
    if (!prov || !configuredIds.has(route.provider_id)) {
      const state: RoleReadiness = {
        role: roleKey,
        label,
        optional: isOptional,
        enabled: true,
        ready: false,
        reason: '供应商未配置密钥',
      };
      roleReadiness[roleKey] = state;
      missingRoles.push(state);
      continue;
    }

    if (!route.model.trim()) {
      const state: RoleReadiness = {
        role: roleKey,
        label,
        optional: isOptional,
        enabled: true,
        ready: false,
        reason: '待选择模型',
      };
      roleReadiness[roleKey] = state;
      missingRoles.push(state);
      continue;
    }

    roleReadiness[roleKey] = {
      role: roleKey,
      label,
      optional: isOptional,
      enabled: true,
      ready: true,
      reason: '已就绪',
    };
  }

  const hasApiKey = configuredProviders.length > 0;
  const modelsConfigured = missingRoles.length === 0;
  return {
    hasApiKey,
    modelsConfigured,
    canComplete: hasApiKey && modelsConfigured,
    configuredProviders,
    missingRoles,
    roleReadiness,
  };
}

export function resolveSetupStatus(
  rawStatus: SetupStatus | undefined | null,
  settings: AppSettings,
  roles: RoleDefinition[],
): SetupStatus {
  if (rawStatus && typeof rawStatus.is_configured === 'boolean') {
    return rawStatus;
  }
  const ev = evaluateLocalSetup(settings, roles);
  const completed = Boolean(ev.canComplete && settings.setup_completed !== false);
  return {
    is_configured: completed,
    has_api_key: ev.hasApiKey,
    models_configured: ev.modelsConfigured,
    setup_completed: completed,
    configured_provider_ids: ev.configuredProviders.map((p) => p.id),
    missing_roles: ev.missingRoles.map((r) => r.role),
    issues: ev.missingRoles.map((r) => `${r.label}：${r.reason}`),
  };
}

export interface RecommendedModelChoice {
  model: string;
  input_price_per_m?: number;
  output_price_per_m?: number;
}

function findMatchingRemote(
  models: RemoteModelInfo[],
  patterns: RegExp[],
): RemoteModelInfo | undefined {
  for (const pat of patterns) {
    const hit = models.find((m) => pat.test(m.id));
    if (hit) return hit;
  }
  return undefined;
}

export function pickRecommendedModel(
  roleKey: string,
  remoteModels: RemoteModelInfo[],
  preset: ProviderPreset | undefined,
): RecommendedModelChoice | null {
  if (remoteModels.length > 0) {
    if (roleKey === 'vision_worker') {
      const visionList = remoteModels.filter((m) => m.vision);
      if (visionList.length === 0) return null;
      const picked =
        findMatchingRemote(visionList, [
          /vl-plus|vision-pro|gemini-2\.5-flash|gpt-4o-mini|gpt-4o|vl-max/i,
        ]) || visionList[0];
      return {
        model: picked.id,
        ...(picked.input_price !== null && picked.output_price !== null
          ? { input_price_per_m: picked.input_price, output_price_per_m: picked.output_price }
          : {}),
      };
    }

    const patterns =
      roleKey === 'text_worker'
        ? [/qwen-plus|deepseek-chat|flash|mini|lite|turbo|32b/i, /pro|max|sonnet|gpt-4o/i]
        : [/qwen-max|deepseek-chat|gemini-2\.5-pro|claude-sonnet|gpt-4\.1|gpt-4o|pro|reasoner/i];

    const picked = findMatchingRemote(remoteModels, patterns) || remoteModels[0];
    return {
      model: picked.id,
      ...(picked.input_price !== null && picked.output_price !== null
        ? { input_price_per_m: picked.input_price, output_price_per_m: picked.output_price }
        : {}),
    };
  }

  const suggested = preset?.suggested_models || [];
  if (suggested.length === 0) return null;

  if (roleKey === 'vision_worker') {
    const v = suggested.find((m) => m.vision);
    if (!v) return null;
    return {
      model: v.id,
      input_price_per_m: v.input_price,
      output_price_per_m: v.output_price,
    };
  }

  const picked =
    roleKey === 'text_worker'
      ? suggested.find((m) => /plus|flash|mini|lite|chat|turbo/i.test(m.id)) || suggested[0]
      : suggested.find((m) => /max|pro|sonnet|chat|gpt-4o/i.test(m.id)) || suggested[0];

  return {
    model: picked.id,
    input_price_per_m: picked.input_price,
    output_price_per_m: picked.output_price,
  };
}

export function alignRoutesToConfiguredProviders(
  settings: AppSettings,
  preferredProviderId: string,
  modelsByProv: Record<string, RemoteModelInfo[]>,
  presets: ProviderPreset[],
  forceRecommendAll = false,
): AppSettings {
  const configured = getConfiguredProviders(settings);
  if (configured.length === 0) return settings;

  const configuredIds = new Set(configured.map((p) => p.id));
  const presetMap = new Map(presets.map((p) => [p.id, p]));
  const primaryProv =
    configured.find((p) => p.id === preferredProviderId) || configured[0];

  // Find a configured provider that has vision models (if any) for vision_worker
  const visionCapableProv =
    configured.find((p) => {
      const remotes = modelsByProv[p.id] || [];
      if (remotes.some((m) => m.vision)) return true;
      const preset = presetMap.get(p.id);
      return Boolean(remotes.length === 0 && preset?.suggested_models.some((m) => m.vision));
    }) || primaryProv;

  const nextRoutes: Record<string, RoleRouteConfig> = { ...settings.routes };

  for (const [roleKey, route] of Object.entries(settings.routes)) {
    const currentProvValid = configuredIds.has(route.provider_id);
    const targetProv =
      !currentProvValid || forceRecommendAll
        ? roleKey === 'vision_worker'
          ? visionCapableProv
          : primaryProv
        : configured.find((p) => p.id === route.provider_id) || primaryProv;

    const remotes = modelsByProv[targetProv.id] || [];
    const preset = presetMap.get(targetProv.id);

    const providerChanged = targetProv.id !== route.provider_id;
    const modelMissingInRemote =
      remotes.length > 0 && !remotes.some((m) => m.id === route.model);
    const shouldReplaceModel =
      forceRecommendAll ||
      providerChanged ||
      !route.model.trim() ||
      modelMissingInRemote;

    if (!shouldReplaceModel) continue;

    const rec = pickRecommendedModel(roleKey, remotes, preset);
    if (rec) {
      nextRoutes[roleKey] = {
        ...route,
        provider_id: targetProv.id,
        model: rec.model,
        ...(rec.input_price_per_m !== undefined
          ? { input_price_per_m: rec.input_price_per_m }
          : {}),
        ...(rec.output_price_per_m !== undefined
          ? { output_price_per_m: rec.output_price_per_m }
          : {}),
      };
    } else {
      nextRoutes[roleKey] = {
        ...route,
        provider_id: targetProv.id,
        model: '',
      };
    }
  }

  return {
    ...settings,
    routes: nextRoutes,
  };
}
