import React from "react";
import { STATUS_LABELS } from "../taskConstants.js";

export function StatusBadge({ status, pulse = false }) {
  return (
    <span className={`badge badge-${status || "pending"}`}>
      <span className={`status-dot ${pulse ? "pulse" : ""}`} />
      <span>{STATUS_LABELS[status] || status}</span>
    </span>
  );
}
