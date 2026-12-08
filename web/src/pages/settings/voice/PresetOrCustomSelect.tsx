"use client";

import { useEffect, useState } from "react";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { SettingsControlProps } from "@/pages/settings/search/settingsControl";

const CUSTOM_OPTION_VALUE = "__custom__";
const VALID_CUSTOM_ID_RE = /^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}$/;

export interface PresetOrCustomSelectProps {
  value: string;
  options: readonly { id: string; label: string }[];
  allowsCustom: boolean;
  disabled?: boolean;
  placeholder: string;
  customInputAriaLabel: string;
  selectTestId: string;
  customInputTestId: string;
  controlProps: SettingsControlProps;
  onCommit: (next: string) => void;
}

export function PresetOrCustomSelect({
  value,
  options,
  allowsCustom,
  disabled,
  placeholder,
  customInputAriaLabel,
  selectTestId,
  customInputTestId,
  controlProps,
  onCommit,
}: PresetOrCustomSelectProps) {
  const isPreset = options.some((opt) => opt.id === value);
  const [editingCustom, setEditingCustom] = useState(Boolean(value && !isPreset));
  const [draft, setDraft] = useState(isPreset ? "" : value);
  const [validationError, setValidationError] = useState<string | null>(null);

  useEffect(() => {
    const matchesPreset = options.some((opt) => opt.id === value);
    if (value && !matchesPreset) {
      setEditingCustom(true);
      setDraft(value);
      setValidationError(null);
    } else if (matchesPreset) {
      setEditingCustom(false);
      setValidationError(null);
    }
  }, [options, value]);

  const commitDraft = () => {
    const trimmed = draft.trim();
    if (!trimmed) {
      setValidationError("Enter a custom ID or choose a preset above.");
      return;
    }
    if (!VALID_CUSTOM_ID_RE.test(trimmed)) {
      setValidationError("Use letters, numbers, or . _ : / - with no spaces.");
      return;
    }
    setValidationError(null);
    if (trimmed !== value) {
      onCommit(trimmed);
    }
  };

  const showCustomInput = allowsCustom && editingCustom && !disabled;

  return (
    <div className="flex flex-col items-end gap-2">
      <Select
        disabled={disabled}
        value={editingCustom && allowsCustom ? CUSTOM_OPTION_VALUE : value}
        onValueChange={(next) => {
          if (next === CUSTOM_OPTION_VALUE) {
            setEditingCustom(true);
            setDraft(isPreset ? "" : value);
            setValidationError(null);
            return;
          }
          setEditingCustom(false);
          setValidationError(null);
          onCommit(next);
        }}
      >
        <SelectTrigger {...controlProps} className="w-60" data-testid={selectTestId}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {options.map((opt) => (
            <SelectItem key={opt.id} value={opt.id}>
              {opt.label}
            </SelectItem>
          ))}
          {allowsCustom && <SelectItem value={CUSTOM_OPTION_VALUE}>Custom ID…</SelectItem>}
        </SelectContent>
      </Select>
      {showCustomInput && (
        <div className="flex w-60 flex-col gap-1">
          <Input
            className="w-full"
            aria-label={customInputAriaLabel}
            aria-invalid={validationError !== null}
            placeholder={placeholder}
            value={draft}
            onChange={(e) => {
              setDraft(e.target.value);
              if (validationError) setValidationError(null);
            }}
            onBlur={commitDraft}
            onKeyDown={(e) => {
              if (e.key === "Enter") commitDraft();
            }}
            data-testid={customInputTestId}
          />
          {validationError && (
            <p
              role="alert"
              className="text-xs text-destructive"
              data-testid={`${customInputTestId}-error`}
            >
              {validationError}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
