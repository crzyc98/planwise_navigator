/**
 * What Cost Comparison asks the API for, given the page's selections. Each
 * request is keyed by these parameters (`useKeyedRequest`), so a selection that
 * changes the figures must appear here.
 */
import {
  compareDCPlanAnalytics,
  compareGrandfatheredCost,
  getForfeitureProjection,
  type DCPlanCohort,
  type DCPlanComparisonResponse,
  type EffectiveYearRequest,
  type ForfeiturePolicy,
  type ForfeitureProjectionParams,
  type ForfeitureProjectionResponse,
  type GrandfatheredCostComparisonResponse,
  type VestingScheduleType,
} from '../services/api';

export interface CostSelections {
  workspaceId: string | undefined;
  scenarioIds: string[];
  anchorId: string;
  cohort: DCPlanCohort;
  costView: 'gross' | 'net';
  vestingSchedule: VestingScheduleType;
  forfeiturePolicy: ForfeiturePolicy;
  grandfatherExisting: boolean;
  grandfatherCutoffYear: number | null;
  /** The chosen effective year, or null where the view can't use one. */
  effectiveYear: number | null;
}

export interface ComparisonRequest {
  workspaceId: string;
  scenarioIds: string[];
  cohort: DCPlanCohort;
  effectiveYear?: EffectiveYearRequest;
}

export function comparisonRequest(view: CostSelections): ComparisonRequest | null {
  if (!view.workspaceId || view.scenarioIds.length === 0) return null;
  const request = { workspaceId: view.workspaceId, scenarioIds: view.scenarioIds, cohort: view.cohort };
  // Only a set effective year makes the comparison depend on the anchor.
  return view.effectiveYear !== null && view.anchorId
    ? { ...request, effectiveYear: { anchorId: view.anchorId, year: view.effectiveYear } }
    : request;
}

export const fetchComparison = (request: ComparisonRequest): Promise<DCPlanComparisonResponse> =>
  compareDCPlanAnalytics(request.workspaceId, request.scenarioIds, false, false, request.cohort,
    undefined, false, request.effectiveYear);

export interface ForfeitureRequest extends ForfeitureProjectionParams {
  workspaceId: string;
}

/**
 * #444: the offsets come from the endpoint the Vesting screens use, joined on
 * (scenario_id, simulation_year). Only the net view needs them, and the
 * grandfathered response carries its own.
 */
export function forfeitureRequest(view: CostSelections): ForfeitureRequest | null {
  if (!view.workspaceId || view.scenarioIds.length === 0) return null;
  if (view.costView !== 'net' || view.grandfatherExisting) return null;
  return {
    workspaceId: view.workspaceId,
    scenarioIds: view.scenarioIds,
    scheduleType: view.vestingSchedule,
    forfeiturePolicy: view.forfeiturePolicy,
    cohort: view.cohort,
  };
}

export const fetchForfeitures = (
  { workspaceId, ...params }: ForfeitureRequest,
): Promise<ForfeitureProjectionResponse> => getForfeitureProjection(workspaceId, params);

export interface GrandfatherRequest {
  workspaceId: string;
  anchorId: string;
  scenarioIds: string[];
  cutoffYear: number;
  vestingSchedule: VestingScheduleType;
  forfeiturePolicy: ForfeiturePolicy;
}

export function grandfatherRequest(view: CostSelections): GrandfatherRequest | null {
  if (!view.grandfatherExisting || view.grandfatherCutoffYear === null) return null;
  if (!view.workspaceId || !view.anchorId) return null;
  return {
    workspaceId: view.workspaceId,
    anchorId: view.anchorId,
    scenarioIds: view.scenarioIds,
    cutoffYear: view.grandfatherCutoffYear,
    vestingSchedule: view.vestingSchedule,
    forfeiturePolicy: view.forfeiturePolicy,
  };
}

export const fetchGrandfatheredCost = (
  request: GrandfatherRequest,
): Promise<GrandfatheredCostComparisonResponse> =>
  compareGrandfatheredCost(request.workspaceId, request.anchorId, request.scenarioIds,
    request.cutoffYear, request.vestingSchedule, request.forfeiturePolicy);
