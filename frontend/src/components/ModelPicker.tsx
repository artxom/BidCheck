import React, { useState, useEffect, useRef } from 'react';
import { Check, Loader2, RefreshCw, ChevronsUpDown, Search } from 'lucide-react';
import type { ProviderConfig, RemoteModelInfo, SuggestedModel } from '../types';
import { isProviderConfigured } from '../utils/setupHelpers';

export interface ModelPickerProps {
  roleIndex: number;
  provider: ProviderConfig | undefined;
  currentModel: string;
  models: RemoteModelInfo[];
  suggestedModels?: SuggestedModel[];
  loading: boolean;
  error: string;
  isVisionRole: boolean;
  isOpen: boolean;
  onToggleOpen: () => void;
  onClosePopover: () => void;
  onRefresh: () => void;
  onSelectModel: (modelId: string, remoteInfo?: RemoteModelInfo) => void;
  onGoConfigureKey: () => void;
}

export const ModelPicker: React.FC<ModelPickerProps> = ({
  roleIndex,
  provider,
  currentModel,
  models,
  suggestedModels = [],
  loading,
  error,
  isVisionRole,
  isOpen,
  onToggleOpen,
  onClosePopover,
  onRefresh,
  onSelectModel,
  onGoConfigureKey,
}) => {
  const [query, setQuery] = useState('');
  const boxRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!isOpen) {
      setQuery('');
      return;
    }
    const timer = setTimeout(() => searchRef.current?.focus(), 20);
    const handleOutside = (e: MouseEvent) => {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) {
        onClosePopover();
      }
    };
    window.addEventListener('mousedown', handleOutside);
    return () => {
      clearTimeout(timer);
      window.removeEventListener('mousedown', handleOutside);
    };
  }, [isOpen, onClosePopover]);

  const hasKey = isProviderConfigured(provider);

  const fallbackModels: RemoteModelInfo[] =
    models.length === 0 && suggestedModels.length > 0
      ? suggestedModels.map((s) => ({
          id: s.id,
          vision: s.vision,
          input_price: s.input_price,
          output_price: s.output_price,
          price_source: 'catalog',
        }))
      : [];

  const displayPool = models.length > 0 ? models : fallbackModels;
  const matchedRemote = displayPool.find((m) => m.id === currentModel);

  const q = query.trim().toLowerCase();
  const ordered = isVisionRole
    ? [...displayPool].sort((a, b) => Number(b.vision) - Number(a.vision) || a.id.localeCompare(b.id))
    : displayPool;
  const filtered = q ? ordered.filter((m) => m.id.toLowerCase().includes(q)) : ordered;
  const exactMatch = q ? displayPool.some((m) => m.id.toLowerCase() === q) : true;
  const openUpward = roleIndex >= 2;

  return (
    <div ref={boxRef} className="relative">
      <div className="flex items-center justify-between mb-0.5">
        <label className="text-[10.5px] text-[#8E8E93]">模型</label>
        <button
          type="button"
          onClick={onRefresh}
          disabled={loading || !hasKey}
          title="从 API 刷新模型列表"
          className="text-[10px] text-[#8E8E93] hover:text-[#007AFF] dark:hover:text-[#409CFF] disabled:opacity-40 flex items-center gap-0.5 transition-colors"
        >
          <RefreshCw className={`w-2.5 h-2.5 ${loading ? 'animate-spin' : ''}`} />
          <span>刷新</span>
        </button>
      </div>

      <button
        type="button"
        onClick={onToggleOpen}
        className={`w-full h-[30px] rounded-[6px] macos-input px-2 text-left flex items-center justify-between gap-1.5 text-[12px] outline-none ${
          currentModel
            ? 'text-[#1D1D1F] dark:text-[#F5F5F7]'
            : 'text-[#FF9500] dark:text-[#FF9F0A]'
        }`}
      >
        <span className="flex items-center gap-1 min-w-0 flex-1">
          <span className="truncate font-mono">{currentModel || '选择模型'}</span>
          {matchedRemote?.vision && (
            <span className="px-1 py-[0.5px] rounded-[3px] bg-[#007AFF]/12 dark:bg-[#0A84FF]/20 text-[#007AFF] dark:text-[#409CFF] text-[9.5px] font-semibold shrink-0">
              VL
            </span>
          )}
        </span>
        <ChevronsUpDown className="w-3 h-3 text-[#8E8E93] shrink-0" />
      </button>

      {isOpen && (
        <div
          className={`absolute left-0 ${
            openUpward ? 'bottom-full mb-1' : 'top-full mt-1'
          } w-[310px] max-w-[calc(100vw-48px)] rounded-[10px] macos-popover p-1.5 z-50`}
        >
          <div className="flex items-center gap-1.5 px-2 h-[28px] rounded-[6px] macos-input mb-1.5">
            <Search className="w-3 h-3 text-[#8E8E93] shrink-0" />
            <input
              ref={searchRef}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && query.trim()) {
                  e.preventDefault();
                  const first = filtered[0];
                  if (first && exactMatch) {
                    onSelectModel(first.id, first);
                  } else if (first && filtered.length === 1) {
                    onSelectModel(first.id, first);
                  } else {
                    onSelectModel(query.trim());
                  }
                  onClosePopover();
                } else if (e.key === 'Escape') {
                  e.stopPropagation();
                  onClosePopover();
                }
              }}
              placeholder="搜索模型或输入接入点…"
              className="flex-1 min-w-0 bg-transparent text-[11.5px] text-[#1D1D1F] dark:text-[#F5F5F7] placeholder:text-[#8E8E93] outline-none font-mono"
            />
          </div>

          {!hasKey ? (
            <div className="py-3 px-2 text-center space-y-2">
              <div className="text-[11.5px] text-[#8E8E93]">未配置供应商密钥</div>
              <button
                type="button"
                onClick={() => {
                  onClosePopover();
                  onGoConfigureKey();
                }}
                className="h-[26px] px-3 rounded-[6px] macos-btn-primary text-[11.5px] font-medium"
              >
                先去配置 API Key
              </button>
            </div>
          ) : loading && displayPool.length === 0 ? (
            <div className="py-4 flex items-center justify-center gap-1.5 text-[11.5px] text-[#8E8E93]">
              <Loader2 className="w-3.5 h-3.5 animate-spin text-[#007AFF] dark:text-[#0A84FF]" />
              <span>拉取模型列表…</span>
            </div>
          ) : (
            <div className="max-h-[180px] overflow-y-auto space-y-0.5">
              {error && models.length === 0 && (
                <div className="px-2 py-1.5 mb-1 rounded-[6px] bg-[#FF3B30]/8 dark:bg-[#FF453A]/14 flex items-center justify-between gap-2">
                  <span className="text-[10.5px] text-[#DC2626] dark:text-[#FF6961] truncate">
                    {error}
                  </span>
                  <button
                    type="button"
                    onClick={onRefresh}
                    className="shrink-0 text-[10.5px] text-[#007AFF] dark:text-[#409CFF] hover:underline"
                  >
                    重试
                  </button>
                </div>
              )}

              {models.length === 0 && fallbackModels.length > 0 && (
                <div className="px-2 pt-0.5 pb-1 text-[10px] text-[#8E8E93]">常用模型</div>
              )}

              {filtered.map((m) => {
                const selected = m.id === currentModel;
                return (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => {
                      onSelectModel(m.id, m);
                      onClosePopover();
                    }}
                    className={`w-full text-left px-2 py-1.5 rounded-[6px] text-[11.5px] flex items-center justify-between gap-2 transition-colors ${
                      selected
                        ? 'bg-[#007AFF] dark:bg-[#0A84FF] text-white'
                        : 'text-[#1D1D1F] dark:text-[#F5F5F7] hover:bg-black/[0.05] dark:hover:bg-white/[0.08]'
                    }`}
                  >
                    <span className="flex items-center gap-1.5 min-w-0 flex-1">
                      <Check
                        className={`w-3 h-3 shrink-0 ${
                          selected ? 'opacity-100' : 'opacity-0'
                        }`}
                      />
                      <span className="truncate font-mono">{m.id}</span>
                    </span>

                    <span className="flex items-center gap-1 shrink-0">
                      {m.vision && (
                        <span
                          className={`px-1 py-[0.5px] rounded-[3px] text-[9.5px] font-semibold ${
                            selected
                              ? 'bg-white/20 text-white'
                              : 'bg-[#007AFF]/12 dark:bg-[#0A84FF]/20 text-[#007AFF] dark:text-[#409CFF]'
                          }`}
                        >
                          VL
                        </span>
                      )}
                      {m.input_price !== null && m.output_price !== null && (
                        <span
                          className={`text-[10px] tabular-nums ${
                            selected ? 'text-white/80' : 'text-[#8E8E93]'
                          }`}
                        >
                          ¥{m.input_price}/{m.output_price}
                        </span>
                      )}
                    </span>
                  </button>
                );
              })}

              {!exactMatch && query.trim() && (
                <button
                  type="button"
                  onClick={() => {
                    onSelectModel(query.trim());
                    onClosePopover();
                  }}
                  className="w-full text-left px-2 py-1.5 rounded-[6px] text-[11.5px] text-[#007AFF] dark:text-[#409CFF] hover:bg-[#007AFF]/10 dark:hover:bg-[#0A84FF]/15 font-mono truncate"
                >
                  使用 &ldquo;{query.trim()}&rdquo;
                </button>
              )}

              {filtered.length === 0 && !query.trim() && (
                <div className="py-3 px-2 text-center text-[11.5px] text-[#8E8E93]">
                  暂无列表，可直接输入模型 ID 后回车
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
};
