import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import api from "@/api/client";
import { usePolling } from "@/lib/polling";
import { usePatient } from "@/contexts/PatientContext";
import {
  FileText,
  AlertCircle,
  AlertTriangle,
  Activity,
  Clock,
  XCircle,
} from "lucide-react";
import type { PipelineStatus } from "@/types";
import { formatDocType, formatStatus } from "@/lib/labels";
import { getBestDate, getStatusClasses } from "@/lib/utils";
import PipelineProgress from "@/components/pipeline/PipelineProgress";

import { useTranslation } from "react-i18next";
export default function DashboardPage() {
  const { t } = useTranslation();

  const { selectedPatient } = usePatient();
  const [documents, setDocuments] = useState<any[]>([]);
  const [pipeline, setPipeline] = useState<PipelineStatus | null>(null);
  const [stats, setStats] = useState({
    total: 0,
    pending: 0,
    unclassified: 0,
    needs_review: 0,
    failed: 0,
  });

  // Rejects if any request fails, so usePolling can back off / stop.
  const fetchData = () => {
    const params: Record<string, any> = { limit: 10 };
    if (selectedPatient) params.patient_id = selectedPatient.id;

    return Promise.all([
      api.get("/documents", { params }).then((res) => {
        setDocuments(res.data.items || []);
        setStats((s) => ({ ...s, total: res.data.total || 0 }));
      }),

      api
        .get("/documents", {
          params: { status: "pending,processing", limit: 1 },
        })
        .then((res) => {
          setStats((s) => ({ ...s, pending: res.data.total || 0 }));
        }),

      api
        .get("/documents", { params: { status: "needs_review", limit: 1 } })
        .then((res) => {
          setStats((s) => ({ ...s, needs_review: res.data.total || 0 }));
        }),

      api
        .get("/documents", { params: { status: "failed", limit: 1 } })
        .then((res) => {
          setStats((s) => ({ ...s, failed: res.data.total || 0 }));
        }),

      api.get("/pipeline/status").then((res) => setPipeline(res.data)),
    ]);
  };

  useEffect(() => {
    fetchData().catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedPatient]);
  // Auto-refresh every 5 seconds to show pipeline progress; paused while
  // the tab is hidden, backoff on errors, stops on 401/403/404.
  usePolling(fetchData, { intervalMs: 5000 });

  return (
    <div className="space-y-6">
      {/* Stats cards */}
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6">
        <StatCard
          icon={FileText}
          label={t("dashboardPage.totalDocuments")}
          value={stats.total}
          href="/documents"
        />
        <StatCard
          icon={Clock}
          label={t("dashboardPage.pending")}
          value={stats.pending}
          href="/documents?status=pending,processing"
        />
        <StatCard
          icon={AlertTriangle}
          label={t("dashboardPage.needsReview")}
          value={stats.needs_review}
          href="/documents?status=needs_review"
          color={stats.needs_review > 0 ? "amber" : undefined}
        />
        <StatCard
          icon={XCircle}
          label={t("dashboardPage.failed")}
          value={stats.failed}
          href="/documents?status=failed"
          color={stats.failed > 0 ? "red" : undefined}
        />
        <StatCard
          icon={AlertCircle}
          label={t("nav.unclassified")}
          value={stats.unclassified}
          href="/unclassified"
        />
        <StatCard
          icon={Activity}
          label={t("dashboardPage.pipeline")}
          value={
            pipeline?.watcher_active
              ? pipeline?.processing
                ? t("dashboardPage.active")
                : t("dashboardPage.idle")
              : t("dashboardPage.stopped")
          }
          href="/settings"
          color={pipeline?.watcher_active ? undefined : "red"}
        />
      </div>

      {/* Pipeline status — richer view of current job + queue */}
      {pipeline && <PipelineProgress status={pipeline} />}
      {pipeline && pipeline.recent_errors?.length > 0 && (
        <div className="rounded-lg border p-4">
          <p className="text-xs font-medium text-muted-foreground mb-1">
            {t("dashboardPage.recentErrors")}
          </p>
          <div className="space-y-1">
            {pipeline.recent_errors.slice(-3).map((err: any, i: number) => (
              <p key={i} className="text-xs text-destructive">
                {err.file}: {err.error}
              </p>
            ))}
          </div>
        </div>
      )}

      {/* Recent documents */}
      <div className="rounded-lg border">
        <div className="flex items-center justify-between border-b p-4">
          <h2 className="font-medium">{t("dashboardPage.recentDocuments")}</h2>
          <Link
            to="/documents"
            className="text-sm text-primary hover:underline"
          >
            {t("dashboardPage.viewAll")}
          </Link>
        </div>
        <div className="divide-y">
          {documents.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">
              {t("dashboardPage.noDocumentsYetDropFiles")}
            </p>
          ) : (
            documents.map((doc) => (
              <Link
                key={doc.id}
                to={`/documents/${doc.id}`}
                className="flex flex-col gap-1 p-3 hover:bg-accent/50 sm:flex-row sm:items-center sm:justify-between sm:gap-3"
              >
                <div className="min-w-0">
                  <p className="truncate text-sm font-medium">
                    {doc.original_filename}
                  </p>
                  <p className="hidden truncate text-xs text-muted-foreground sm:block">
                    {formatDocType(doc.doc_type)} | {getBestDate(doc) || "—"} |{" "}
                    {doc.patient_name || t("dashboardPage.unclassified")}
                  </p>
                </div>
                <div className="flex min-w-0 items-center justify-between gap-2 sm:shrink-0 sm:justify-end">
                  <p className="min-w-0 truncate text-xs text-muted-foreground sm:hidden">
                    {formatDocType(doc.doc_type)} | {getBestDate(doc) || "—"} |{" "}
                    {doc.patient_name || t("dashboardPage.unclassified")}
                  </p>
                  <span
                    className={`shrink-0 rounded-full px-2 py-0.5 text-xs ${getStatusClasses(doc.status)}`}
                  >
                    {formatStatus(doc.status)}
                  </span>
                </div>
              </Link>
            ))
          )}
        </div>
      </div>
    </div>
  );
}

function StatCard({
  icon: Icon,
  label,
  value,
  href,
  color,
}: {
  icon: any;
  label: string;
  value: string | number;
  href: string;
  color?: "red" | "amber";
}) {
  const colorClasses =
    color === "red"
      ? "border-destructive/25 bg-destructive-soft/50"
      : color === "amber"
        ? "border-warning/25 bg-warning-soft/50"
        : "";
  const iconColor =
    color === "red"
      ? "text-destructive"
      : color === "amber"
        ? "text-warning"
        : "text-muted-foreground";
  const valueColor =
    color === "red"
      ? "text-destructive"
      : color === "amber"
        ? "text-warning"
        : "";

  return (
    <Link
      to={href}
      className={`rounded-lg border p-4 transition-colors hover:bg-accent/50 ${colorClasses}`}
    >
      <div className="flex items-center gap-3">
        <Icon className={`h-5 w-5 ${iconColor}`} />
        <div>
          <p className="text-sm text-muted-foreground">{label}</p>
          <p className={`text-xl font-semibold ${valueColor}`}>{value}</p>
        </div>
      </div>
    </Link>
  );
}
