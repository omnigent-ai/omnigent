// Answering the Lead's open question (`openFactoryQuestion`) from a Lead chat's composer: it
// pre-fills the suggested answer, and offers its send for the question tray's "Use this".
import { createContext, useEffect, useRef, useState } from "react";
import { create } from "zustand";
import type { AnyBlock } from "@/lib/blocks";
import { openFactoryQuestion, openFactoryQuestionReply } from "@/lib/factoryReply";

/** The open question as plain values, so a selector can compare it shallowly. */
export interface OpenFactoryQuestion {
  question: string;
  suggestion: string | null;
  /** The id of the reply that ends on the question, when it has one. */
  replyItemId: string | null;
  /** The finished reply text that ends on the question. */
  replyText: string;
  /** The reply holds the same block twice, so no card can tell which is the open one. */
  repeated: boolean;
}

/** What a composer offers its chat's open question; its card is a stub while it's offered. */
export interface FactoryQuestionAnswer extends OpenFactoryQuestion {
  /** Sends *answer* as the owner's message; `false` when the composer can't send it now. */
  send: (answer: string) => boolean;
}

/** The text a Factory block is in, so its card can tell the open question from a copy. */
export const FactoryReplyTextContext = createContext<string | null>(null);

/** The id of the reply text item a Factory block is in, when it has one. */
export const FactoryReplyItemContext = createContext<string | null>(null);

const useOfferedAnswers = create<Readonly<Record<string, FactoryQuestionAnswer>>>(() => ({}));
// The reply each chat's owner cleared or changed the pre-fill for, so it doesn't come back.
const declinedPrefills = new Map<string, string>();
// What each kept composer was pre-filled with, so a remount tells its own fill from the owner's text.
const filledPrefills = new Map<string, Prefill>();

/** The open question, or `null`; *waitingCount* counts the owner's sends not posted yet. */
export function openFactoryQuestionOf(
  blocks: readonly AnyBlock[],
  waitingCount: number,
): OpenFactoryQuestion | null {
  const fence = openFactoryQuestion(blocks, waitingCount);
  const reply = openFactoryQuestionReply(blocks, waitingCount);
  if (fence === null || reply === null) return null;
  return {
    question: fence.question,
    suggestion: fence.suggestion ?? null,
    replyItemId: reply.itemId,
    replyText: reply.text,
    repeated: reply.repeatsQuestion,
  };
}

/** The answer a chat's composer offers its open question, if it offers one. */
export function useFactoryQuestionAnswer(
  conversationId: string | null,
): FactoryQuestionAnswer | undefined {
  return useOfferedAnswers((offers) =>
    conversationId === null ? undefined : offers[conversationId],
  );
}

interface Prefill {
  conversationId: string;
  /** The reply it was filled for, so the same question asked again is a new one. */
  key: string;
  text: string;
}

/**
 * Pre-fills an empty composer with the open question's suggested answer, and offers *send*
 * to the question's tray. Returns whether the composer still shows that pre-fill unedited.
 * *fill* must put text in the composer without saving it as a draft.
 */
export function useFactoryQuestionComposer({
  conversationId,
  composerKey,
  open,
  text,
  canFill,
  canAnswer,
  fill,
  send,
}: {
  conversationId: string | null;
  /** Names a composer whose text outlives it (a side chat's), or `null` for one whose doesn't. */
  composerKey: string | null;
  open: OpenFactoryQuestion | null;
  /** The composer's whole text, quotes included. */
  text: string;
  /** Editable, and holding nothing but *text*: no attachments, quotes or tags. */
  canFill: boolean;
  canAnswer: boolean;
  fill: (text: string) => void;
  send: (answer: string) => boolean;
}): boolean {
  const [prefill, setPrefill] = useState<Prefill | null>(null);
  const question = open?.question ?? null;
  const suggestion = open?.suggestion ?? null;
  const replyItemId = open?.replyItemId ?? null;
  const replyText = open?.replyText ?? null;
  const repeated = open?.repeated ?? false;
  const prefillKey =
    open === null || suggestion === null ? null : `${open.replyItemId ?? ""}\n${open.replyText}`;
  useEffect(() => {
    if (prefill !== null) {
      // Switching chats restores that chat's own draft in place of this one.
      if (prefill.conversationId !== conversationId) setPrefill(null);
      else if (prefill.key !== prefillKey) {
        // Answered (a send clears it), or a newer reply moved on: take back what's unedited.
        if (composerKey !== null) filledPrefills.delete(composerKey);
        if (text === prefill.text) fill("");
        setPrefill(null);
      } else if (text !== prefill.text) {
        if (composerKey !== null) filledPrefills.delete(composerKey);
        declinedPrefills.set(prefill.conversationId, prefill.key);
        setPrefill(null);
      }
      return;
    }
    if (conversationId === null || !canFill) return;
    // Remounted over its own unedited pre-fill: take it up again, to keep or take back.
    const filled = composerKey === null ? undefined : filledPrefills.get(composerKey);
    if (filled?.conversationId === conversationId && filled.text === text) {
      setPrefill(filled);
      return;
    }
    if (prefillKey === null || suggestion === null || text.trim() !== "") return;
    if (declinedPrefills.get(conversationId) === prefillKey) return;
    const next = { conversationId, key: prefillKey, text: suggestion };
    if (composerKey !== null) filledPrefills.set(composerKey, next);
    fill(suggestion);
    setPrefill(next);
  }, [prefill, conversationId, composerKey, prefillKey, suggestion, text, canFill, fill]);

  const sendRef = useRef(send);
  useEffect(() => {
    sendRef.current = send;
  });
  useEffect(() => {
    if (!canAnswer || conversationId === null || question === null || replyText === null) return;
    const offer: FactoryQuestionAnswer = {
      question,
      suggestion,
      replyItemId,
      replyText,
      repeated,
      send: (answer) => sendRef.current(answer),
    };
    useOfferedAnswers.setState((offers) => ({ ...offers, [conversationId]: offer }), true);
    return () =>
      useOfferedAnswers.setState((offers) => {
        if (offers[conversationId] !== offer) return offers;
        const { [conversationId]: _withdrawn, ...rest } = offers;
        return rest;
      }, true);
  }, [canAnswer, conversationId, question, suggestion, replyItemId, replyText, repeated]);

  return prefill?.conversationId === conversationId && prefill.text === text;
}

/** Forgets every offer and declined or kept pre-fill; for tests. */
export function resetFactoryQuestionAnswers(): void {
  declinedPrefills.clear();
  filledPrefills.clear();
  useOfferedAnswers.setState({}, true);
}
