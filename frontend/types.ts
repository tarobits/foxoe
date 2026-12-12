/** Browser-side contracts for validated configuration, controller state and sanitized source snapshots. */
import type { IconName } from './icons';
export type { IconName } from './icons';
/** Nullable overrides; absent or null colors use the renderer's defaults. */
export interface KeyColors { iconColor?: string | null; textColor?: string | null; backgroundColor?: string | null }
/** Registered launcher metadata; image names resolve through the app-owned digest map. */
export interface Application extends KeyColors { id: string; name: string; url: string; icon: IconName | null; textSize: number; image?: string | null; images?: Record<string, string>; screens?: unknown[] }
/** Polling configuration that names an appliance environment variable instead of embedding a secret. */
export interface Source { id: string; name: string; url: string; interval: number; authEnv: string }
/** Legacy rule operands with explicit value types and allowlisted comparison operators. */
export interface ComparisonFields { source: string; path: string; operator: 'eq' | 'ne' | 'gt' | 'gte' | 'lt' | 'lte' | 'contains' | 'exists' | 'missing' | 'truthy' | 'falsy'; value: string | number | boolean | null }
/** A comparison leaf or recursive AND/OR group with optional logical negation. */
export type Condition = (ComparisonFields & { kind: 'comparison'; negate?: boolean }) | { kind: 'and' | 'or'; negate?: boolean; children: Condition[] };
/** Discriminated display changes applied in list order when their condition matches. */
export type RuleAction = { target: 'textColor' | 'backgroundColor' | 'iconColor'; color: string | null } | { target: 'visible'; visible: boolean } | { target: 'text' | 'title'; text: string } | { target: 'icon'; icon: IconName | null };
/** Persisted rules support legacy fields alongside optional condition trees and action lists. */
export interface WidgetRule extends ComparisonFields { condition?: Condition | null; actions?: RuleAction[] | null; target: 'textColor' | 'backgroundColor' | 'iconColor' | 'visible'; color: string | null; visible: boolean }
/** Shared typography, color overrides and conditional rules for widgets and child items. */
export interface WidgetAppearance { textColor?: string | null; backgroundColor?: string | null; iconColor?: string | null; fontSize?: number | null; fontWeight?: number | null; italic?: boolean; verticalAlign?: 'top' | 'middle' | 'bottom' | null; align?: 'left' | 'center' | 'right'; rules: WidgetRule[] }
/** Shared editable content; the server additionally restricts layout to top-level widgets. */
export interface WidgetElement extends WidgetAppearance { id: string; kind: 'clock' | 'text' | 'value' | 'list' | 'icon' | 'layout'; title: string; showTitle?: boolean; text: string; source: string; path: string; itemPath: string; unit: string; icon?: IconName | null; formula?: string; decimals?: number | null }
/** A composed item's zero-based track position and occupied row/column spans. */
export interface WidgetItem extends WidgetElement { row: number; column: number; rowSpan: number; columnSpan: number }
/** A dashboard rectangle with track weights and an optional composed item grid. */
export interface Widget extends WidgetElement { x: number; y: number; w: number; h: number; padding: number; gap: number; allowOverlap?: boolean; columns: number[]; rows: number[]; items: WidgetItem[] }
/** Versioned configuration whose revision participates in optimistic save conflict detection. */
export interface Config { gridVersion: 2; revision: number; title: string; locale: 'en' | 'de'; brightness: number; apps: Application[]; sources: Source[]; widgets: Widget[] }
/** Resolved device preview data; image is a content digest rather than a registered image name. */
export interface DeckButton extends KeyColors { id: string; label: string; icon: IconName | null; textSize?: number; image?: string | null; disabled?: boolean }
/** Runtime browser ownership and device status plus the current fifteen-slot key projection. */
export interface DeckState { connected: boolean; device: string; deviceEnabled?: boolean; activeApp: string | null; generation: number; configRevision: number; buttons: (DeckButton | null)[] }
/** A sanitized source snapshot; value and timestamp may remain from the last successful fetch. */
export interface DataEntry { value: unknown; error: string | null; updatedAt: number | null }
