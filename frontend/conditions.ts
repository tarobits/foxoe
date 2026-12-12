/** Adapt persisted legacy rules into the condition and action forms used by editors. */
import type { Condition, WidgetRule, RuleAction } from './types';

/** Expose explicit ordered actions, falling back to the legacy single-action fields. */
export function ruleActions(rule: WidgetRule): RuleAction[] {
  return rule.actions ?? [rule.target === 'visible' ? { target: 'visible', visible: rule.visible } : { target: rule.target, color: rule.color }];
}

/** Expose a condition tree without mutating a legacy comparison-only rule. */
export function ruleCondition(rule: WidgetRule): Condition {
  return rule.condition ?? { kind: 'comparison', source: rule.source, path: rule.path, operator: rule.operator, value: rule.value };
}

/** Count all condition nodes so recursive editors share the server's total-node budget. */
export function conditionCount(node: Condition): number {
  return 1 + (node.kind === 'comparison' ? 0 : node.children.reduce((sum, child) => sum + conditionCount(child), 0));
}
