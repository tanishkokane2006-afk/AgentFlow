import React from "react";
import { IconRefresh } from "../Icons.jsx";
import { StatusBadge } from "./StatusBadge.jsx";

export function SystemStatusPopover({
  health,
  healthLoading,
  userEmail,
  onRefresh,
  onLogout,
}) {
  const redisStatus = health?.redis || "disabled";

  return (
    <div className="status-popover" role="dialog" aria-label="System status">
      <div className="popover-header">
        <span>System Status</span>
        <button
          type="button"
          className="btn btn-ghost btn-xs btn-with-icon"
          onClick={onRefresh}
          disabled={healthLoading}
        >
          <IconRefresh className={healthLoading ? "spin" : ""} width={12} height={12} />
          <span>Refresh</span>
        </button>
      </div>
      <div className="popover-row">
        <span>Backend API</span>
        <StatusBadge status={health?.status || "pending"} />
      </div>
      <div className="popover-row">
        <span>Supabase DB</span>
        <StatusBadge status={health?.database || "pending"} />
      </div>
      <div className="popover-row">
        <span>Local LLM (Ollama)</span>
        <StatusBadge status={health?.ollama || "pending"} />
      </div>
      <div className="popover-row">
        <span>Redis Cache (Advisory)</span>
        <StatusBadge status={redisStatus === "error" ? "degraded" : redisStatus} />
      </div>
      {health?.ollama_model && (
        <div className="popover-row">
          <span>Model</span>
          <code className="mono tiny">{health.ollama_model}</code>
        </div>
      )}
      <div className="popover-divider" />
      <div className="popover-row">
        <span className="muted tiny break-any">{userEmail}</span>
        <button type="button" className="btn btn-ghost btn-xs" onClick={onLogout}>
          Sign out
        </button>
      </div>
    </div>
  );
}
