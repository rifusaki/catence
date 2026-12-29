import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { createReadStream } from 'node:fs';
import { createInterface } from 'node:readline';
import { EVENT_WINDOW_PAST_DAYS, TRAININGPEAKS_HISTORY_DAYS_BACK, TRAININGPEAKS_PLANNED_DAYS_AHEAD } from '../ingestion/providers/registry.js';
import { createServer } from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import type { CatencePaths } from '../../contracts/runtime.js';
import type { Provider } from '../../contracts/staging.js';
import { normalizeProgress, STALE_RUN_TIMEOUT_MS, type SyncProgressSnapshot, type SyncProgressState, type SyncStage } from '../../contracts/progress.js';
import { buildRetrievalIndex } from '../../core/retrieval/index.js';
import { defaultFromDate, ensurePaths, requireIntervalsConfig } from '../../core/runtime/configuration.js';
import { createSyncLogger, type SyncLogger } from '../../core/logging.js';
import { athleteProviderEnvironment } from '../../core/runtime/secrets.js';
import { importJsonl } from '../ingestion/importer.js';
import { IntervalsExtractor } from '../ingestion/providers/intervals.js';
import { completeStravaAuthorization, disconnectStrava, getStravaAuthorizationUrl, syncStravaGear, syncStravaRoutes } from '../ingestion/providers/strava/service.js';
import { reconcileRouteSources } from '../normalization/routes.js';
import { setManualActivityLink, unlinkActivitySource } from '../normalization/activities/linking.js';
import { BODY_BATTERY_DAILY_METRICS, BODY_BATTERY_METRIC_NAMES, importBodyBatteryMetrics, importSourceEntity } from '../normalization/normalizers.js';
import { CatenceDatabase, openReadOnlyRepository, ReadOnlyDatabaseError } from '../storage/database.js';
import type { CatenceStore } from '../storage/store.js';
import { mergeProgress, ProgressPump, readRunningProgress, removeProgressSidecar, writeProgressSidecar, PROGRESS_KEEPALIVE_MS } from '../storage/progress-sidecar.js';
import { withDataWriteLock } from '../storage/write-lock.js';

type SyncProviderChoice = 'intervals' | 'garmin' | 'trainingpeaks';
export type ProviderChoice = SyncProviderChoice | 'strava' | 'all';
type CursorSource = 'cursor' | 'bootstrap' | 'initial' | 'explicit';
type DateWindow = { fromDate: string; toDate: string; source: CursorSource };
type SyncResult = {
  runId: string | null;
  provider: SyncProviderChoice;
  fromDate: string | null;
  dailyFromDate: string | null;
  dailyToDate: string | null;
  activityFromDate: string | null;
  activityToDate: string | null;
  toDate: string;
  dailyCursorSource: CursorSource | null;
  activityCursorSource: CursorSource | null;
  refreshedActivities: boolean;
  skipped: boolean;
};

function packageRoot(): string {
  return path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
}

// Mirrors python/catence/providers/garmin/worker.py fetch windows: the events
// listing looks back a year and scheduled workouts start three months ago, so
// only rows inside those windows are authoritative for deletion sweeps.
const GARMIN_EVENTS_LOOKBACK_DAYS = 365;
const GARMIN_SCHEDULED_MONTHS_BACK = 3;

export type GarminStagedInventory = {
  events: string[];
  scheduled: string[];
  routes: string[];
  routeListingFailed: boolean;
};

/**
 * Read the ids the Garmin worker just staged. A route extraction error (or a
 * route that only received the worker's fallback id) means the listing is not
 * authoritative and must never drive a mirror-delete sweep.
 */
export async function readGarminStagedInventory(stagedManifestPath: string): Promise<GarminStagedInventory> {
  const inventory: GarminStagedInventory = { events: [], scheduled: [], routes: [], routeListingFailed: false };
  const file = createReadStream(stagedManifestPath, { encoding: 'utf8' });
  const lines = createInterface({ input: file, crlfDelay: Infinity });
  for await (const line of lines) {
    if (!line.trim()) continue;
    let record: unknown;
    try {
      record = JSON.parse(line);
    } catch {
      continue; // The importer owns malformed-line reporting.
    }
    const candidate = record as { kind?: unknown; provider?: unknown; endpoint?: unknown; entityType?: unknown; remoteId?: unknown };
    if (candidate?.kind === 'extraction_error' && candidate.provider === 'garmin' && (candidate.endpoint === 'routes' || candidate.endpoint === 'route-service/routes' || candidate.endpoint === 'course-service/course')) {
      inventory.routeListingFailed = true;
      continue;
    }
    if (candidate?.kind !== 'source_entity' || candidate.provider !== 'garmin') continue;
    if (candidate.entityType === 'event' && typeof candidate.remoteId === 'string') inventory.events.push(candidate.remoteId);
    if (candidate.entityType === 'scheduled_workout' && typeof candidate.remoteId === 'string') inventory.scheduled.push(candidate.remoteId);
    if (candidate.entityType === 'route' && typeof candidate.remoteId === 'string') {
      if (candidate.remoteId.startsWith('routes:')) inventory.routeListingFailed = true;
      else inventory.routes.push(candidate.remoteId);
    }
  }
  return inventory;
}

/**
 * Delete calendar entities that the latest Garmin listing no longer contains.
 * The staging manifest is the authority on which ids were just fetched; any
 * in-window row of the same type missing from it was deleted (or un-enrolled)
 * upstream and would otherwise linger as a ghost.
 */
export async function reconcileGarminCalendarEntities(database: CatenceDatabase, stagedManifestPath: string, log?: Pick<SyncLogger, 'warn'>): Promise<void> {
  const inventory = await readGarminStagedInventory(stagedManifestPath);

  const now = new Date();
  const eventCutoff = new Date(now.getTime() - GARMIN_EVENTS_LOOKBACK_DAYS * 86_400_000).toISOString().slice(0, 10);
  const scheduledCutoff = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - GARMIN_SCHEDULED_MONTHS_BACK, 1)).toISOString().slice(0, 10);
  await database.deleteMissingCalendarEntities('garmin', ['event'], inventory.events, eventCutoff);
  await database.deleteMissingCalendarEntities('garmin', ['scheduled_workout'], inventory.scheduled, scheduledCutoff);
  // Saved routes are a full listing every run, so the database mirrors the
  // active Garmin list: sources missing from the staged manifest were deleted
  // upstream and are removed, and routes left without any source go too.
  // Skip the sweep when the listing failed: an empty keep-list would otherwise
  // erase every mirrored route.
  if (inventory.routeListingFailed) {
    log?.warn('Skipping Garmin route mirror reconciliation because the saved-route listing did not complete');
    return;
  }
  await reconcileRouteSources(database, 'garmin', inventory.routes);
}

type GarminWorkerOutcome = { code: number | null; signal: NodeJS.Signals | null };

function baseProgress(runId: string, provider: string, stage: SyncStage): SyncProgressState {
  return {
    runId, provider, stage, currentStep: null,
    completedUnits: 0, totalUnits: null, percentComplete: 0, elapsedSeconds: 0,
    estimatedRemainingSeconds: null, heartbeatAt: new Date().toISOString(),
  };
}

/**
 * Run the standalone swim-length backfill without progress streaming.
 * The backfill reads every archived Garmin FIT (already on disk) and emits
 * source_entity rows for any swim that actually contains length messages;
 * importing them is idempotent, so re-parsing already-imported swims is
 * harmless.
 */
function runSwimBackfillProcess(
  arguments_: string[],
  environment: { cwd: string; env: NodeJS.ProcessEnv },
  log: SyncLogger,
): Promise<GarminWorkerOutcome> {
  return new Promise((resolve) => {
    const child = spawn('uv', arguments_, { ...environment, stdio: ['ignore', 'pipe', 'pipe'] });
    const stdout: string[] = [];
    const stderr: string[] = [];
    child.stdout.on('data', (chunk: Buffer) => stdout.push(chunk.toString('utf8')));
    child.stderr.on('data', (chunk: Buffer) => stderr.push(chunk.toString('utf8')));
    child.on('error', (error) => {
      log.error('Garmin swim-backfill process could not be started', { error: error.message });
      resolve({ code: 1, signal: null });
    });
    child.on('close', (code, signal) => {
      const out = stdout.join('').trim();
      const err = stderr.join('').trim();
      if (out) log.info(`[garmin swim_backfill] ${out}`);
      if (err) log.error(`[garmin swim_backfill] ${err}`);
      resolve({ code, signal });
    });
  });
}

async function backfillGarminSwimLengths(
  database: CatenceDatabase,
  paths: CatencePaths,
  parentRunId: string,
  log: SyncLogger,
): Promise<void> {
  const output = path.join(paths.staging, 'garmin', `${parentRunId}.swim_lengths.jsonl`);
  await mkdir(path.dirname(output), { recursive: true });
  // Fresh file for deterministic counting; a stale file would make
  // line counting ambiguous.
  try {
    const { rm } = await import('node:fs/promises');
    await rm(output, { force: true });
  } catch {
    // Best-effort cleanup.
  }
  // The swim list is queried here and handed to the Python worker as a file:
  // the child must never open DuckDB itself because the parent holds the
  // write lock for the whole run. Only activities without per-length rows are
  // handed over: re-parsing every archived FIT on every sync cost ~23s/run
  // with nothing new to stage.
  const activitiesFile = path.join(paths.staging, 'garmin', `${parentRunId}.swim_activities.json`);
  const pendingSwims = await database.garminSwimActivitySourcesWithoutLengths();
  if (pendingSwims.length === 0) {
    log.info('Garmin swim backfill skipped: every swim activity already has lengths', { parentRunId });
    return;
  }
  await writeFile(activitiesFile, JSON.stringify(pendingSwims));
  const arguments_ = [
    'run',
    'python',
    '-m',
    'python.catence.providers.garmin.swim_backfill',
    '--data-dir',
    paths.root,
    '--output',
    output,
    '--activities',
    activitiesFile,
  ];
  const environment = {
    cwd: packageRoot(),
    env: { ...(await athleteProviderEnvironment(paths)), UV_PROJECT_ENVIRONMENT: process.env.UV_PROJECT_ENVIRONMENT ?? path.join(paths.root, 'python-venv') },
  };
  const outcome = await runSwimBackfillProcess(arguments_, environment, log);
  if (outcome.code !== 0) {
    throw new Error(`Garmin swim_backfill exited with code ${outcome.code}${outcome.signal ? ` (${outcome.signal})` : ''}.`);
  }
  if (!existsSync(output)) {
    log.info('Garmin swim backfill produced no output file', { parentRunId });
    return;
  }
  const content = await readFile(output, 'utf8');
  const lines = content.split('\n').filter((line) => line.trim().length > 0);
  if (lines.length === 0) {
    log.info('Garmin swim backfill produced no staged lengths', { parentRunId });
    return;
  }
  const backfillRunId = randomUUID();
  const imported = await importJsonl(database, backfillRunId, output, log);
  log.info('Imported swim lengths from automatic backfill', { parentRunId, backfillRunId, staged: lines.length, imported });
}

/**
 * Run the Garmin staging worker with streamed stdout/stderr so progress and
 * errors surface in real time instead of buffering until the child exits.
 * Progress NDJSON lines (kind 'progress') are normalized and persisted as
 * throttled heartbeats; other output is forwarded to the sync logger.
 */
function runStagingWorker(
  runId: string,
  provider: 'garmin' | 'trainingpeaks',
  arguments_: string[],
  environment: { cwd: string; env: NodeJS.ProcessEnv },
  pump: ProgressPump,
  log: SyncLogger,
  onInterruptReady: (kill: () => void) => void,
): Promise<GarminWorkerOutcome> {
  return new Promise((resolve) => {
    const child = spawn('uv', arguments_, { ...environment, stdio: ['ignore', 'pipe', 'pipe'] });
    let killTimer: NodeJS.Timeout | undefined;
    onInterruptReady(() => {
      if (child.exitCode !== null || child.signalCode !== null) return;
      child.kill('SIGTERM');
      killTimer = setTimeout(() => {
        if (child.exitCode !== null || child.signalCode !== null) return;
        child.kill('SIGKILL');
      }, 10_000);
      killTimer.unref();
    });
    const buffer = (stream: NodeJS.ReadableStream, sink: (line: string) => void): void => {
      let pending = '';
      stream.on('data', (chunk: Buffer) => {
        pending += chunk.toString('utf8');
        let newline: number;
        while ((newline = pending.indexOf('\n')) >= 0) {
          const line = pending.slice(0, newline).trim();
          pending = pending.slice(newline + 1);
          if (line) sink(line);
        }
      });
      stream.on('end', () => {
        const line = pending.trim();
        if (line) sink(line);
      });
    };
    buffer(child.stdout, (line) => {
      let parsed: unknown;
      try {
        parsed = JSON.parse(line);
      } catch {
        log.info(`[${provider}] ${line}`);
        return;
      }
      if (typeof parsed === 'object' && parsed !== null && (parsed as { kind?: unknown }).kind === 'progress') {
        const state = normalizeProgress(parsed);
        if (state) pump.publish(state);
        return;
      }
      log.info(`[${provider}] ${line}`);
    });
    buffer(child.stderr, (line) => {
      let parsed: unknown;
      try {
        parsed = JSON.parse(line);
      } catch {
        log.error(`[${provider}] ${line}`);
        return;
      }
      if (typeof parsed === 'object' && parsed !== null && (parsed as { kind?: unknown }).kind === 'stage_timings') {
        log.info('Staging worker stage timings', parsed as Record<string, unknown>);
        return;
      }
      log.error(`[${provider}] ${line}`);
    });
    child.on('error', (error) => {
      if (killTimer) clearTimeout(killTimer);
      resolve({ code: 1, signal: null });
      log.error('Garmin staging worker could not be started', { runId, error: error.message });
    });
    child.on('close', (code, signal) => {
      if (killTimer) clearTimeout(killTimer);
      if (code === 0) pump.setStageImporting();
      resolve({ code, signal });
    });
  });
}

/**
 * Trap termination signals for the duration of a sync run so an interrupted
 * run is marked 'interrupted' in sync_runs instead of being left as a zombie
 * 'running' row. The process exit code mirrors the received signal.
 */async function runWithInterruptGuard(
  runId: string,
  database: CatenceDatabase,
  onInterrupt: () => void,
  state: { interrupted: boolean },
  work: () => Promise<void>,
): Promise<void> {
  let exitCode = 0;
  const handler = (signal: NodeJS.Signals): void => {
    if (state.interrupted) return;
    state.interrupted = true;
    exitCode = signal === 'SIGINT' ? 130 : signal === 'SIGTERM' ? 143 : 129;
    void database.markRunInterrupted(runId).catch(() => undefined);
    try {
      onInterrupt();
    } catch {
      // The child may not exist yet; the run is still marked interrupted.
    }
  };
  process.once('SIGINT', handler);
  process.once('SIGTERM', handler);
  process.once('SIGHUP', handler);
  try {
    await work();
  } finally {
    process.removeListener('SIGINT', handler);
    process.removeListener('SIGTERM', handler);
    process.removeListener('SIGHUP', handler);
    if (state.interrupted) process.exitCode = exitCode;
  }
}

async function syncProvider(database: CatenceDatabase, paths: CatencePaths, provider: SyncProviderChoice, options: { explicitFrom?: string; toDate: string; advanceCursor: boolean; refreshActivities: boolean; backfill: boolean }, log: SyncLogger): Promise<SyncResult> {
  const explicitWindow: DateWindow | null = options.explicitFrom ? { fromDate: options.explicitFrom, toDate: options.toDate, source: 'explicit' } : null;
  const uncoveredExplicitWindow = async (cursorName: 'daily' | 'activities'): Promise<DateWindow | null> => {
    if (!explicitWindow) return null;
    if (!options.backfill) return explicitWindow;
    const window = await database.resolveBackfillWindow(provider, cursorName, explicitWindow.fromDate, explicitWindow.toDate, options.refreshActivities);
    return window ? { ...window, source: 'explicit' } : null;
  };
  const dailyWindow = explicitWindow ? await uncoveredExplicitWindow('daily') : await database.resolveIncrementalWindow(provider, 'daily', options.toDate, defaultFromDate(), 3);
  const activityWindow = explicitWindow ? await uncoveredExplicitWindow('activities') : await database.resolveIncrementalWindow(provider, 'activities', options.toDate, defaultFromDate(), 14);
  const hasProviderWork = provider === 'intervals' ? activityWindow !== null : provider === 'trainingpeaks' ? true : dailyWindow !== null || activityWindow !== null;
  if (!hasProviderWork) {
    log.debug('No uncovered work; skipping provider', { provider, daily: dailyWindow ?? null, activities: activityWindow ?? null });
    return {
      runId: null, provider, fromDate: null,
      dailyFromDate: dailyWindow?.fromDate ?? null, dailyToDate: dailyWindow?.toDate ?? null,
      activityFromDate: activityWindow?.fromDate ?? null, activityToDate: activityWindow?.toDate ?? null,
      toDate: options.toDate, dailyCursorSource: dailyWindow?.source ?? null, activityCursorSource: activityWindow?.source ?? null,
      refreshedActivities: provider === 'garmin' && options.refreshActivities, skipped: true,
    };
  }
  const fromDate = [dailyWindow?.fromDate, activityWindow?.fromDate].filter((date): date is string => Boolean(date)).sort()[0]
    ?? (provider === 'trainingpeaks' ? new Date(Date.now() - TRAININGPEAKS_HISTORY_DAYS_BACK * 86_400_000).toISOString().slice(0, 10) : '');
  const runId = await database.beginRun(provider, fromDate);
  log.info('Starting sync run', {
    runId, provider, fromDate, toDate: options.toDate,
    dailyFrom: dailyWindow?.fromDate ?? null, dailyTo: dailyWindow?.toDate ?? null,
    activityFrom: activityWindow?.fromDate ?? null, activityTo: activityWindow?.toDate ?? null,
    backfill: options.backfill, refreshActivities: options.refreshActivities,
  });
  let extractionStarted = false;
  const guard: { interrupted: boolean } = { interrupted: false };
  const pump = new ProgressPump(runId, provider, { database, paths, log });
  pump.start();
  try {
    if (provider === 'intervals') {
      const environment = await athleteProviderEnvironment(paths);
      const config = requireIntervalsConfig(environment);
      extractionStarted = true;
      pump.setStage('intervals');
      await runWithInterruptGuard(runId, database, () => undefined, guard, async () => {
        await new IntervalsExtractor(database, paths, config.apiKey, config.athleteId, log).sync(runId, activityWindow, !options.backfill || options.refreshActivities);
      });
    } else if (provider === 'trainingpeaks') {
      const output = path.join(paths.staging, 'trainingpeaks', `${runId}.jsonl`);
      await mkdir(path.dirname(output), { recursive: true });
      // History accumulation: the fetch reaches 30 days back, but workouts a
      // previous run already stored are handed to the worker so the past is
      // staged once and never overwritten. The future 14-day window re-stages
      // every run. Backfill deliberately does not apply to this provider.
      const fromDate = new Date(Date.now() - TRAININGPEAKS_HISTORY_DAYS_BACK * 86_400_000).toISOString().slice(0, 10);
      const toDate = new Date(Date.now() + TRAININGPEAKS_PLANNED_DAYS_AHEAD * 86_400_000).toISOString().slice(0, 10);
      const knownWorkouts = path.join(paths.staging, 'trainingpeaks', `${runId}.known-workouts.json`);
      await writeFile(knownWorkouts, JSON.stringify(await database.knownTrainingPeaksWorkoutIds()));
      const arguments_ = ['run', 'python', '-m', 'python.catence.providers.trainingpeaks.cli', '--from', fromDate, '--to', toDate, '--known-workouts', knownWorkouts, '--data-dir', paths.root, '--output', output, '--run-id', runId];
      let interruptChild: (() => void) | null = null;
      await runWithInterruptGuard(runId, database, () => interruptChild?.(), guard, async () => {
        const environment = await athleteProviderEnvironment(paths);
        if (!environment.TP_AUTH_COOKIE) {
          throw new Error('TrainingPeaks auth cookie is not configured. Set it with: catence-data --athlete <id> secret set --provider trainingpeaks --field authCookie --value-stdin');
        }
        extractionStarted = true;
        pump.setStage('trainingpeaks');
        const outcome = await runStagingWorker(
          runId,
          'trainingpeaks',
          arguments_,
          {
            cwd: packageRoot(),
            env: { ...environment, UV_PROJECT_ENVIRONMENT: process.env.UV_PROJECT_ENVIRONMENT ?? path.join(paths.root, 'python-venv') },
          },
          pump,
          log,
          (kill) => { interruptChild = kill; },
        );
        if (!guard.interrupted && outcome.code !== 0) {
          throw new Error(`TrainingPeaks staging worker exited with code ${outcome.code}${outcome.signal ? ` (${outcome.signal})` : ''}.`);
        }
      });
      if (!guard.interrupted && existsSync(output)) {
        await importJsonl(database, runId, output, log);
      }
    } else {
      const output = path.join(paths.staging, 'garmin', `${runId}.jsonl`);
      const knownActivities = path.join(paths.staging, 'garmin', `${runId}.known-activities.json`);
      await mkdir(path.dirname(knownActivities), { recursive: true });
      // An explicit refresh intentionally provides no known hashes, causing
      // the staging worker to re-fetch Garmin activity details, files, and
      // streams even when the list-summary hash is unchanged.
      await writeFile(knownActivities, JSON.stringify(options.refreshActivities ? {} : await database.knownActivitySummaryHashes('garmin')));
      extractionStarted = true;
      const requestedConcurrency = Number.parseInt(process.env.CATENCE_GARMIN_CONCURRENCY ?? '5', 10);
      const workerConcurrency = Number.isFinite(requestedConcurrency) && requestedConcurrency > 0 ? Math.trunc(requestedConcurrency) : 5;
      const arguments_ = ['run', 'python', '-m', 'python.catence.providers.garmin.cli', '--from', fromDate, '--to', options.toDate, '--data-dir', paths.root, '--output', output, '--run-id', runId, '--known-activities', knownActivities, '--concurrency', String(workerConcurrency)];
      if (dailyWindow) arguments_.push('--daily-from', dailyWindow.fromDate, '--daily-to', dailyWindow.toDate);
      else arguments_.push('--skip-daily');
      if (activityWindow) arguments_.push('--activity-from', activityWindow.fromDate, '--activity-to', activityWindow.toDate);
      else arguments_.push('--skip-activities');
      if (options.backfill && !options.refreshActivities) arguments_.push('--historical-only');
      // Data-completeness catch-up: stores synced before lactate-threshold
      // history capture only hold the latest singleton point. When no
      // per-day LT observations exist yet, widen the worker's LT window to
      // the athlete's first activity so the history backfills once; the
      // condition self-clears after the first successful import.
      if (!(await database.hasGarminLactateThresholdHistory())) {
        const earliest = await database.earliestActivityStartDate('garmin');
        if (earliest) arguments_.push('--lt-history-from', earliest);
      }
      // Calendar-events coverage backfill: a store whose activities predate
      // the short lookback gets exactly one deep pull (to its earliest
      // activity); once an older event lands, normal syncs stay narrow.
      const eventsShortFrom = new Date(Date.now() - EVENT_WINDOW_PAST_DAYS * 86_400_000).toISOString().slice(0, 10);
      const needsEventBackfill = !(await database.hasCalendarEventOlderThan('garmin', eventsShortFrom));
      const earliestActivity = needsEventBackfill ? await database.earliestActivityStartDate('garmin') : null;
      if (needsEventBackfill && earliestActivity && earliestActivity < eventsShortFrom) {
        arguments_.push('--events-from', earliestActivity);
      }
      const workerStartedAt = Date.now();
      let interruptChild: (() => void) | null = null;
      await runWithInterruptGuard(runId, database, () => interruptChild?.(), guard, async () => {
        const outcome = await runStagingWorker(
          runId,
          'garmin',
          arguments_,
          {
            cwd: packageRoot(),
            env: { ...(await athleteProviderEnvironment(paths)), UV_PROJECT_ENVIRONMENT: process.env.UV_PROJECT_ENVIRONMENT ?? path.join(paths.root, 'python-venv') },
          },
          pump,
          log,
          (kill) => { interruptChild = kill; },
        );
        if (!guard.interrupted && outcome.code !== 0) {
          throw new Error(`Garmin staging worker exited with code ${outcome.code}${outcome.signal ? ` (${outcome.signal})` : ''}.`);
        }
      });
      log.info('Garmin staging worker finished', { runId, durationMs: Date.now() - workerStartedAt, concurrency: workerConcurrency });
      if (!guard.interrupted) {
        if (!existsSync(output)) throw new Error('Garmin staging worker completed without writing a JSONL manifest.');
        let phaseStartedAt = Date.now();
        await importJsonl(database, runId, output, log);
        log.info('Garmin staging import finished', { runId, durationMs: Date.now() - phaseStartedAt });
        phaseStartedAt = Date.now();
        await reconcileGarminCalendarEntities(database, output, log);
        log.info('Garmin calendar reconciliation finished', { runId, durationMs: Date.now() - phaseStartedAt });
        if (provider === 'garmin') {
          try {
            phaseStartedAt = Date.now();
            await backfillGarminSwimLengths(database, paths, runId, log);
            log.info('Garmin swim-length backfill finished', { runId, durationMs: Date.now() - phaseStartedAt });
          } catch (error) {
            log.warn('Garmin swim-length backfill after sync failed', {
              runId,
              error: error instanceof Error ? error.message : String(error),
            });
          }
        }
      }
    }
  } catch (error) {
    if (!guard.interrupted) {
      const message = error instanceof Error ? error.message : String(error);
      log.error('Sync run failed', { runId, provider, error: message, stack: error instanceof Error ? error.stack : undefined });
      await database.addError(runId, provider, 'sync', null, message, true);
      await database.heartbeatRun(runId, baseProgress(runId, provider, 'failed')).catch(() => undefined);
    }
  } finally {
    pump.stop();
    if (guard.interrupted) {
      await database.markRunInterrupted(runId);
      log.warn('Sync run interrupted', { runId, provider });
    } else {
      await database.finishRun(runId);
      await pump.publishFinal(baseProgress(runId, provider, 'completed'));
    }
    await removeProgressSidecar(paths, runId).catch(() => undefined);
    const [run] = await database.rows<{ status: string; error_count: number }>(
      'SELECT status, error_count FROM sync_runs WHERE run_id = $runId',
      { runId },
    );
    log.info('Sync run finished', { runId, provider, status: run?.status ?? 'unknown', errorCount: run?.error_count ?? 0 });
  }
  if (!guard.interrupted && options.advanceCursor && !options.explicitFrom && extractionStarted && provider !== 'trainingpeaks') {
    await database.advanceIncrementalCursor(provider, 'daily', runId, options.toDate, 3);
    await database.advanceIncrementalCursor(provider, 'activities', runId, options.toDate, 14);
  }
  return {
    runId, provider, fromDate,
    dailyFromDate: dailyWindow?.fromDate ?? null, dailyToDate: dailyWindow?.toDate ?? null,
    activityFromDate: activityWindow?.fromDate ?? null, activityToDate: activityWindow?.toDate ?? null,
    toDate: options.toDate, dailyCursorSource: dailyWindow?.source ?? null, activityCursorSource: activityWindow?.source ?? null,
    refreshedActivities: provider === 'garmin' && options.refreshActivities, skipped: false,
  };
}

export async function initializeDataStore(paths: CatencePaths): Promise<Record<string, unknown>> {
  await ensurePaths(paths);
  const database = await CatenceDatabase.open(paths);
  await database.close();
  return { dataDir: paths.root, database: paths.database, message: 'Catence data store is ready. Run sync to import provider data.' };
}

export type SyncDataOptions = { store?: CatenceStore };

export async function syncData(paths: CatencePaths, provider: ProviderChoice, explicitFrom?: string, advanceCursor = true, refreshActivities = false, backfill = false, options: SyncDataOptions = {}): Promise<Record<string, unknown>> {
  await ensurePaths(paths);
  if (provider === 'strava') {
    const gear = await syncStravaGear(paths, true, options);
    const routes = await syncStravaRoutes(paths, options);
    return { provider, result: { gear, routes } };
  }
  const database = options.store ? await options.store.database() : await CatenceDatabase.open(paths);
  const log = createSyncLogger(paths);
  try {
    const timedOutRuns = await database.interruptStaleSyncRuns(STALE_RUN_TIMEOUT_MS);
    if (timedOutRuns.runIds.length > 0) {
      log.warn('Marked stale sync runs as timed out', { runIds: timedOutRuns.runIds, timeoutMs: STALE_RUN_TIMEOUT_MS });
    }
    for (const runId of timedOutRuns.runIds) {
      await removeProgressSidecar(paths, runId).catch(() => undefined);
    }
    const providers: SyncProviderChoice[] = provider === 'all' ? ['intervals', 'garmin', 'trainingpeaks'] : [provider];
    const toDate = new Date().toISOString().slice(0, 10);
    const runs: SyncResult[] = [];
    for (const source of providers) runs.push(await syncProvider(database, paths, source, { explicitFrom, toDate, advanceCursor, refreshActivities, backfill }, log));
    const executedRuns = runs.filter((run) => !run.skipped);
    if (executedRuns.length > 0) {
      // The per-provider pumps already stopped (sidecars removed, runs marked
      // completed), but buildRetrievalIndex still holds the single-writer DB
      // lock, so /dashboard reads as unavailable. Hold a non-terminal sidecar
      // for the last executed run so /sync/status keeps reporting running and
      // the Status Sync button stays disabled through local post-processing.
      const last = [...executedRuns].reverse().find((run) => run.runId);
      let indexingKeepalive: NodeJS.Timeout | null = null;
      const holdIndexingProgress = (): Promise<void> =>
        last?.runId
          ? writeProgressSidecar(paths, last.runId, {
              ...baseProgress(last.runId, last.provider, 'importing'),
              currentStep: 'building retrieval index',
              percentComplete: 99,
            }).catch((error: unknown) => {
              log.debug('Indexing progress sidecar write failed', {
                runId: last.runId,
                error: error instanceof Error ? error.message : String(error),
              });
            })
          : Promise.resolve();
      if (last?.runId) {
        await holdIndexingProgress();
        indexingKeepalive = setInterval(() => {
          void holdIndexingProgress();
        }, PROGRESS_KEEPALIVE_MS);
        indexingKeepalive.unref?.();
      }
      try {
        const indexStartedAt = Date.now();
        const index = await buildRetrievalIndex(database);
        log.info('Rebuilt retrieval index after sync', { documents: index.documents, mode: index.mode, watermark: index.watermark, durationMs: Date.now() - indexStartedAt });
      } finally {
        if (indexingKeepalive) clearInterval(indexingKeepalive);
        if (last?.runId) await removeProgressSidecar(paths, last.runId).catch(() => undefined);
      }
    }
    return { runIds: runs.flatMap((run) => run.runId ? [run.runId] : []), runs, timedOutRuns: timedOutRuns.runIds };
  } finally {
    await database.close();
  }
}

export async function retryDataSync(paths: CatencePaths, previousRunId: string): Promise<Record<string, unknown>> {
  await ensurePaths(paths);
  const database = await CatenceDatabase.open(paths);
  try {
    await database.interruptStaleSyncRuns(STALE_RUN_TIMEOUT_MS);
    const previous = await database.getRun(previousRunId);
    if (!previous) throw new Error(`No sync run found for ${previousRunId}.`);
    if (previous.provider === 'strava') throw new Error('Retry Strava gear sync with `catence-data sync --provider strava`.');
    const log = createSyncLogger(paths);
    const run = await syncProvider(database, paths, previous.provider, { explicitFrom: previous.from_date, toDate: new Date().toISOString().slice(0, 10), advanceCursor: false, refreshActivities: false, backfill: false }, log);
    return { retriedRun: previousRunId, runId: run.runId, run };
  } finally {
    await database.close();
  }
}

export async function connectStrava(paths: CatencePaths, code: string | undefined, redirectUri: string): Promise<unknown> {
  return code ? completeStravaAuthorization(paths, code, redirectUri) : getStravaAuthorizationUrl(paths, redirectUri);
}

const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '::1', '[::1]']);

/** Validate a local OAuth return address before opening a callback listener. */
export function loopbackStravaRedirect(redirectUri: string): URL {
  let parsed: URL;
  try {
    parsed = new URL(redirectUri);
  } catch {
    throw new Error('--redirect-uri must be an absolute URL.');
  }
  if (parsed.protocol !== 'http:' || !LOOPBACK_HOSTS.has(parsed.hostname) || !parsed.port) {
    throw new Error('--callback requires an http loopback --redirect-uri with an explicit port.');
  }
  return parsed;
}

type StravaCallbackResult = { code: string; state: string | null };

function readStravaCallback(requestUrl: string | undefined, callback: URL): StravaCallbackResult {
  const received = new URL(requestUrl ?? '/', callback);
  if (received.pathname !== callback.pathname) throw new Error('Strava returned to an unexpected callback path.');
  const error = received.searchParams.get('error');
  if (error) throw new Error(`Strava authorization was declined or failed: ${error}.`);
  const code = received.searchParams.get('code');
  if (!code) throw new Error('Strava callback did not include an authorization code.');
  return { code, state: received.searchParams.get('state') };
}

function callbackPage(response: import('node:http').ServerResponse, success: boolean): void {
  response.writeHead(success ? 200 : 400, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' });
  response.end(success
    ? '<!doctype html><title>Catence connected</title><p>Strava is connected to Catence. You can close this tab.</p>'
    : '<!doctype html><title>Catence authorization failed</title><p>Strava authorization did not complete. Return to the terminal for details.</p>');
}

/**
 * Complete Strava OAuth through a short-lived loopback callback listener.
 *
 * The authorization URL is emitted through the caller so the CLI can keep
 * stdout machine-readable for the final connection result.
 */
export async function connectStravaWithCallback(
  paths: CatencePaths,
  redirectUri: string,
  onAuthorizationUrl: (url: string) => void,
  timeoutMs = 300_000,
): Promise<unknown> {
  const callback = loopbackStravaRedirect(redirectUri);
  if (!Number.isInteger(timeoutMs) || timeoutMs < 1_000) throw new Error('OAuth callback timeout must be at least one second.');
  const expectedState = randomUUID();
  const listener = createServer();
  const callbackResult = new Promise<StravaCallbackResult>((resolve, reject) => {
    listener.once('error', reject);
    listener.on('request', (request, response) => {
      if (request.method !== 'GET') {
        response.writeHead(405, { allow: 'GET' }).end();
        return;
      }
      try {
        const result = readStravaCallback(request.url, callback);
        if (result.state !== expectedState) throw new Error('Strava callback state did not match this authorization request.');
        callbackPage(response, true);
        resolve(result);
      } catch (error) {
        callbackPage(response, false);
        reject(error);
      }
    });
  });

  try {
    await new Promise<void>((resolve, reject) => {
      listener.once('error', reject);
      listener.listen(Number(callback.port), callback.hostname.replace(/^\[|\]$/g, ''), () => {
        listener.off('error', reject);
        resolve();
      });
    });
    const authorization = await getStravaAuthorizationUrl(paths, callback.toString());
    if (!authorization.authorizationUrl) throw new Error('Strava did not return an authorization URL.');
    const authorizationUrl = new URL(authorization.authorizationUrl);
    authorizationUrl.searchParams.set('state', expectedState);
    onAuthorizationUrl(authorizationUrl.toString());
    const timed = Promise.race<StravaCallbackResult>([
      callbackResult,
      new Promise<never>((_, reject) => setTimeout(() => reject(new Error('Timed out waiting for the Strava callback.')), timeoutMs)),
    ]);
    const { code } = await timed;
    return completeStravaAuthorization(paths, code, callback.toString());
  } finally {
    if (listener.listening) await new Promise<void>((resolve) => listener.close(() => resolve()));
  }
}

export async function disconnectStravaAccount(paths: CatencePaths): Promise<{ provider: 'strava'; disconnected: true }> {
  await disconnectStrava(paths);
  return { provider: 'strava', disconnected: true };
}

export async function linkActivity(paths: CatencePaths, source: string, activity: string): Promise<Record<string, string>> {
  await ensurePaths(paths);
  await withDataWriteLock(paths, async () => {
    const database = await CatenceDatabase.open(paths);
    try { await setManualActivityLink(database, source, activity); } finally { await database.close(); }
  });
  return { source, activity, method: 'manual' };
}

export async function unlinkActivity(paths: CatencePaths, source: string): Promise<Record<string, string>> {
  await ensurePaths(paths);
  await withDataWriteLock(paths, async () => {
    const database = await CatenceDatabase.open(paths);
    try { await unlinkActivitySource(database, source); } finally { await database.close(); }
  });
  return { source, method: 'source' };
}

export async function dataStatus(paths: CatencePaths): Promise<Record<string, unknown>> {
  await ensurePaths(paths);
  const database = await CatenceDatabase.open(paths);
  try { return await database.status(); } finally { await database.close(); }
}

export async function syncProgress(paths: CatencePaths): Promise<SyncProgressSnapshot> {
  await ensurePaths(paths);
  // Live progress must stay readable while a sync run holds the single-writer
  // DuckDB lock, so the running set comes from sidecar heartbeat files first.
  const sidecars = await readRunningProgress(paths);
  let dbRunning: SyncProgressState[] = [];
  let dbRecent: SyncProgressState[] = [];
  try {
    const repository = await openReadOnlyRepository(paths);
    try {
      const snapshot = await repository.progress();
      dbRunning = snapshot.running;
      dbRecent = snapshot.recent;
    } finally {
      await repository.close();
    }
  } catch (error) {
    if (!(error instanceof ReadOnlyDatabaseError)) throw error;
  }
  return mergeProgress(dbRunning, dbRecent, sidecars);
}

export async function rebuildRetrievalIndex(paths: CatencePaths): Promise<Record<string, unknown>> {
  if (!existsSync(paths.database)) throw new Error('No Catence database exists yet. Complete a sync before building the retrieval index.');
  const database = await CatenceDatabase.open(paths);
  try { return await buildRetrievalIndex(database); } finally { await database.close(); }
}

export async function importStagedFile(paths: CatencePaths, provider: ProviderChoice, filePath: string): Promise<Record<string, unknown>> {
  if (!existsSync(paths.database)) throw new Error('No Catence database exists yet. Complete a sync before importing staged records.');
  if (!existsSync(filePath)) throw new Error(`Staging file not found: ${filePath}`);
  const database = await CatenceDatabase.open(paths);
  try {
    const runId = randomUUID();
    const importedRecords = await importJsonl(database, runId, filePath);
    return { runId, provider, importedRecords };
  } finally {
    await database.close();
  }
}

export async function resolveExtractionErrors(
  paths: CatencePaths,
  opts: { runIds?: string[]; provider?: string; before?: string; all?: boolean } = {},
): Promise<Record<string, unknown>> {
  if (!existsSync(paths.database)) throw new Error('No Catence database exists yet.');
  const database = await CatenceDatabase.open(paths);
  try {
    const resolved = await database.resolveErrors({
      runIds: opts.runIds,
      provider: opts.provider as Provider | undefined,
      before: opts.before,
      all: opts.all,
    });
    return { resolvedErrors: resolved };
  } finally {
    await database.close();
  }
}

type ReimportRow = {
  provider: string; entity_type: string; remote_id: string; parent_remote_id: string | null;
  occurred_on: string | null; source_updated_at: string | null; raw_object_hash: string | null;
  payload_json: string; extension_json: string;
};

const BODY_BATTERY_DATE_FALLBACK_KEYS = ['id', 'date', 'calendarDate'] as const;
const BODY_BATTERY_KEY_PATTERN = /^[A-Za-z0-9_]+$/;
const BODY_BATTERY_PAYLOAD_KEYS: readonly string[] = [
  ...new Set(BODY_BATTERY_DAILY_METRICS.flatMap((metric) => metric.keys)),
];

for (const key of [...BODY_BATTERY_DATE_FALLBACK_KEYS, ...BODY_BATTERY_PAYLOAD_KEYS]) {
  if (!BODY_BATTERY_KEY_PATTERN.test(key)) {
    throw new Error(`Invalid Body Battery JSON key for SQL projection: ${key}`);
  }
}

type ProjectedBodyBatteryRow = {
  remote_id: string;
  occurred_on: string | null;
  raw_object_hash: string | null;
} & Record<string, unknown>;

function buildProjectedBodyBatteryPayload(row: ProjectedBodyBatteryRow): Record<string, unknown> {
  const payload: Record<string, unknown> = {};
  for (const key of BODY_BATTERY_DATE_FALLBACK_KEYS) {
    const value = row[`payload_${key}`];
    if (typeof value === 'string' && value.length > 0) payload[key] = value;
  }
  for (const key of BODY_BATTERY_PAYLOAD_KEYS) {
    const value = row[`bb_${key}`];
    if (typeof value === 'number' && Number.isFinite(value)) payload[key] = value;
  }
  return payload;
}

/** Rebuild Garmin Body Battery daily metrics from archived source entities without contacting providers. */
export async function reimportBodyBattery(paths: CatencePaths): Promise<Record<string, unknown>> {
  if (!existsSync(paths.database)) throw new Error('No Catence database exists yet. Complete a sync before re-importing Body Battery metrics.');
  return withDataWriteLock(paths, async () => {
    const database = await CatenceDatabase.open(paths);
    try {
      // Bound scan/sort memory for large DuckDB stores; this connection is dedicated to this lock scope.
      await database.run('SET threads = 1');
      await database.run('SET preserve_insertion_order = false');
      const dateFallbackProjections = BODY_BATTERY_DATE_FALLBACK_KEYS
        .map((key) => `json_extract_string(payload_json, '$.${key}') AS "payload_${key}"`)
        .join(',\n               ');
      const metricProjections = BODY_BATTERY_PAYLOAD_KEYS
        .map((key) => `try_cast(json_extract_string(payload_json, '$.${key}') AS DOUBLE) AS "bb_${key}"`)
        .join(',\n               ');
      const nonNullPredicate = BODY_BATTERY_PAYLOAD_KEYS
        .map((key) => `isfinite("bb_${key}")`)
        .join(' OR ');
      const rows = await database.rows<ProjectedBodyBatteryRow>(`
        SELECT *
        FROM (
          SELECT remote_id,
                 CAST(occurred_on AS VARCHAR) AS occurred_on,
                 raw_object_hash,
                 ${dateFallbackProjections},
                 ${metricProjections}
          FROM source_entities
          WHERE provider = 'garmin'
            AND entity_type IN ('daily_health', 'wellness')
        ) AS projected
        WHERE ${nonNullPredicate}
        ORDER BY occurred_on,
                 CASE WHEN remote_id LIKE 'stats:%' OR remote_id LIKE 'user_summary:%' THEN 1 ELSE 0 END,
                 remote_id
      `);
      const metricListSql = BODY_BATTERY_METRIC_NAMES.map((name) => `'${name}'`).join(', ');
      await database.run('BEGIN TRANSACTION');
      try {
        await database.run(
          `DELETE FROM daily_metrics WHERE provider = 'garmin' AND metric_name IN (${metricListSql})`,
        );
        for (const row of rows) {
          await importBodyBatteryMetrics(
            database,
            'garmin',
            row.occurred_on,
            buildProjectedBodyBatteryPayload(row),
            row.raw_object_hash,
          );
        }
        await database.run('COMMIT');
      } catch (error) {
        await database.run('ROLLBACK').catch(() => undefined);
        throw error;
      }
      const counts = await database.rows<{ metric_name: string; count: number | bigint }>(
        `SELECT metric_name, count(*) AS count
         FROM daily_metrics
         WHERE provider = 'garmin' AND metric_name IN (${metricListSql})
         GROUP BY metric_name
         ORDER BY metric_name`,
      );
      const countsByMetric = Object.fromEntries(
        counts.map((row) => [row.metric_name, Number(row.count)]),
      );
      const bodyBatteryDays = countsByMetric.body_battery ?? 0;
      const totalBodyBatteryMetrics = Object.values(countsByMetric).reduce((sum, count) => sum + count, 0);
      return {
        reimportedEntities: rows.length,
        bodyBatteryDays,
        totalBodyBatteryMetrics,
        countsByMetric,
      };
    } finally {
      await database.close();
    }
  });
}

/** Fill missing sleep scores from retained Garmin sleep sessions without replacing existing scores. */
export async function reimportSleepScores(paths: CatencePaths): Promise<Record<string, unknown>> {
  if (!existsSync(paths.database)) throw new Error('No Catence database exists yet. Complete a sync before re-importing sleep scores.');
  return withDataWriteLock(paths, async () => {
    const database = await CatenceDatabase.open(paths);
    try {
      const count = async () => Number((await database.rows<{ count: number | bigint }>(
        `SELECT count(*) AS count FROM daily_metrics WHERE provider = 'garmin' AND metric_name = 'sleep_score'`,
      ))[0]?.count ?? 0);
      const before = await count();
      await database.run(`
        INSERT INTO daily_metrics (provider, metric_date, metric_name, value_number, value_text, unit, raw_object_hash)
        SELECT 'garmin', occurred_on, 'sleep_score', score, NULL, 'score', raw_object_hash
        FROM (
          SELECT occurred_on, raw_object_hash,
            try_cast(json_extract_string(payload_json, '$.sleepScores.overall.value') AS DOUBLE) AS score,
            row_number() OVER (PARTITION BY occurred_on ORDER BY session_id) AS row_num
          FROM health_sessions
          WHERE provider = 'garmin' AND session_type = 'sleep' AND occurred_on IS NOT NULL
        ) candidates
        WHERE row_num = 1 AND score BETWEEN 0 AND 100
        ON CONFLICT (provider, metric_date, metric_name) DO NOTHING
      `);
      const after = await count();
      return { insertedScores: after - before, totalScores: after };
    } finally {
      await database.close();
    }
  });
}

/**
 * Re-run normalization over already-captured nutrition entities without
 * contacting any provider. Idempotent upserts let a fixed normalizer backfill
 * previously mis-parsed nutrition_days/nutrition_items from stored payloads.
 */
export async function reimportNutrition(paths: CatencePaths): Promise<Record<string, unknown>> {
  if (!existsSync(paths.database)) throw new Error('No Catence database exists yet. Complete a sync before re-importing nutrition.');
  const database = await CatenceDatabase.open(paths);
  try {
    const rows = await database.rows<ReimportRow>(
      `SELECT provider, entity_type, remote_id, parent_remote_id, occurred_on, source_updated_at, raw_object_hash,
              cast(payload_json AS VARCHAR) AS payload_json, cast(extension_json AS VARCHAR) AS extension_json
       FROM source_entities
       WHERE entity_type IN ('nutrition_log', 'nutrition_day')
       ORDER BY provider, occurred_on, remote_id`,
    );
    for (const row of rows) {
      await importSourceEntity(database, {
        kind: 'source_entity', schemaVersion: 1, provider: row.provider as Provider, entityType: row.entity_type,
        remoteId: row.remote_id, parentRemoteId: row.parent_remote_id, occurredOn: row.occurred_on, sourceUpdatedAt: row.source_updated_at,
        rawObjectHash: row.raw_object_hash, payload: parseJsonObject(row.payload_json), extension: parseJsonObject(row.extension_json),
      });
    }
    const days = (await database.rows<{ count: number | bigint }>('SELECT count(*) AS count FROM nutrition_days'))[0]?.count ?? 0;
    const items = (await database.rows<{ count: number | bigint }>('SELECT count(*) AS count FROM nutrition_items'))[0]?.count ?? 0;
    return { reimportedEntities: rows.length, nutritionDays: Number(days), nutritionItems: Number(items) };
  } finally {
    await database.close();
  }
}

/**
 * Re-run normalization over already-captured Garmin weigh-in entities without
 * contacting any provider. Stores synced before beta.5 staged weigh_ins
 * payloads but never projected them to daily_metrics, so this backfills
 * weight_kg from stored payloads. Idempotent upserts make it safe to re-run.
 */
export async function reimportWeight(paths: CatencePaths): Promise<Record<string, unknown>> {
  if (!existsSync(paths.database)) throw new Error('No Catence database exists yet. Complete a sync before re-importing weight.');
  const database = await CatenceDatabase.open(paths);
  try {
    const rows = await database.rows<ReimportRow>(
      `SELECT provider, entity_type, remote_id, parent_remote_id, occurred_on, source_updated_at, raw_object_hash,
              cast(payload_json AS VARCHAR) AS payload_json, cast(extension_json AS VARCHAR) AS extension_json
       FROM source_entities
       WHERE provider = 'garmin' AND entity_type = 'body_composition'
       ORDER BY occurred_on, remote_id`,
    );
    for (const row of rows) {
      await importSourceEntity(database, {
        kind: 'source_entity', schemaVersion: 1, provider: row.provider as Provider, entityType: row.entity_type,
        remoteId: row.remote_id, parentRemoteId: row.parent_remote_id, occurredOn: row.occurred_on, sourceUpdatedAt: row.source_updated_at,
        rawObjectHash: row.raw_object_hash, payload: parseJsonObject(row.payload_json), extension: parseJsonObject(row.extension_json),
      });
    }
    const weights = (await database.rows<{ count: number | bigint }>(`SELECT count(*) AS count FROM daily_metrics WHERE metric_name = 'weight_kg'`))[0]?.count ?? 0;
    return { reimportedEntities: rows.length, weightObservations: Number(weights) };
  } finally {
    await database.close();
  }
}

function parseJsonObject(value: string | null): Record<string, unknown> {
  if (!value) return {};
  try { return JSON.parse(value) as Record<string, unknown>; } catch { return {}; }
}
