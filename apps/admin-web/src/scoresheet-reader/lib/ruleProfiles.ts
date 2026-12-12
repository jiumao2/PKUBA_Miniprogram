import { ruleProfiles as catalog, foulEditorOptions as sharedFoulEditorOptions, foulMarkLabel } from '@pkuba/scoresheet-domain';
import type { FoulCode, FoulMarkStyle, RuleProfileId } from '../types';

export type FoulEditorGroup = 'player' | 'coach' | 'post_foul';
export type FoulSuffix = '' | '1' | '2' | '3' | 'c';
export type FoulSubject = 'player' | 'head_coach' | 'assistant_coach' | 'post_foul';

interface FoulMarkingDefinition {
  id: string;
  code: FoulCode;
  style: FoulMarkStyle;
  subjects: string[];
  editor_groups: FoulEditorGroup[];
  allowed_suffixes: FoulSuffix[];
}

interface RuleProfileDefinition {
  label: string;
  effective_from: string;
  enabled_in_editor: boolean;
  foul_markings: FoulMarkingDefinition[];
}

export interface FoulEditorOption {
  code: FoulCode;
  catalogId: string;
  markStyle: FoulMarkStyle;
  allowedSuffixes: FoulSuffix[];
}

const ruleProfiles = catalog as Record<RuleProfileId, RuleProfileDefinition>;

export function ruleProfileLabel(profileId: RuleProfileId): string {
  return ruleProfiles[profileId]?.label ?? profileId;
}

export function foulEditorOptions(
  profileId: RuleProfileId,
  group: FoulEditorGroup,
  row?: "player" | "coach",
  displacedCoachFoul = false,
): FoulEditorOption[] {
  return sharedFoulEditorOptions(profileId, group, row, displacedCoachFoul);
}

export function foulOptionLabel(options: FoulEditorOption[]): string {
  return options.map((option) => foulMarkLabel(option.code, option.markStyle)).join(' / ');
}

export function ruleProfileAllowsFoulMarking(
  profileId: RuleProfileId,
  code: FoulCode,
  markStyle: FoulMarkStyle = 'plain',
  subject?: FoulSubject,
  suffix?: FoulSuffix,
): boolean {
  return (ruleProfiles[profileId]?.foul_markings ?? []).some(
    (marking) => marking.code === code
      && marking.style === markStyle
      && (subject === undefined || marking.subjects.includes(subject))
      && (suffix === undefined || marking.allowed_suffixes.includes(suffix)),
  );
}
