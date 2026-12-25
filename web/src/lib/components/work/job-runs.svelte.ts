import { getJSON, type JobRun, type JobRunsData } from "$lib/api";

// The run history each job has read, and what of it is opened out. One per page.
export class JobRunHistory {
  byJob = $state<Record<string, JobRun[]>>({});
  loading = $state<Record<string, boolean>>({});
  error = $state<Record<string, string>>({});
  showAll = $state<Record<string, boolean>>({});
  revealed = $state<Record<number, boolean>>({});

  async load(jobId: string) {
    this.loading = { ...this.loading, [jobId]: true };
    this.error = { ...this.error, [jobId]: "" };
    try {
      const result = await getJSON<JobRunsData>(`/api/work/jobs/${encodeURIComponent(jobId)}/runs`);
      this.byJob = { ...this.byJob, [jobId]: result.runs };
    } catch (error) {
      this.error = { ...this.error, [jobId]: error instanceof Error ? error.message : "Could not load runs." };
    } finally {
      this.loading = { ...this.loading, [jobId]: false };
    }
  }
}
