// Answering the Lead's open question (`openFactoryQuestion`) from a Lead chat's composer: it
// pre-fills the suggested answer, and offers its send to the question's card for "Use this".
import { createContext, useEffect, useRef, useState } from "react";
import { create } from "zustand";
import type { AnyBlock } from "@/lib/blocks";
import { openFactoryQuestion, openFactoryQuestionText } from "@/lib/factoryReply";

/** The open question as plain values, so a selector can compare it shallowly. */
export interface OpenFactoryQuestion {
  question: string;
  suggestion: string | null;
  /** The finished reply text that ends on the question. */
  replyText: string;
}

/** What a composer offers its chat's open question card. */
export interface FactoryQuestionAnswer extends OpenFactoryQuestion {
  /** Sends *answer* as the owner's message; `false` when the composer can't send it now. */
  send: (answer: string) => boolean;
}

/** The text a Factory block is in, so its card can tell the open question from a copy. */
export const FactoryReplyTextContext = createContext<string | null>(null);

const useOfferedAnswers = create<Readonly<Record<string, FactoryQuestionAnswer>>>(() => ({}));
// The question each chat's owner cleared or changed the pre-fill for, so it doesn't come back.
const declinedPrefills = new Map<string, string>();

/** The open question, or `null`; *waitingCount* counts the owner's sends not posted yet. */
export function openFactoryQuestionOf(
  blocks: readonly AnyBlock[],
  waitingCount: number,
): OpenFactoryQuestion | null {
  const fence = openFactoryQuestion(blocks, waitingCount);
  const replyText = openFactoryQuestionText(blocks, waitingCount);
  if (fence === null || replyText === null) return null;
  return { question: fence.question, suggestion: fence.suggestion ?? null, replyText };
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
  /** The question and suggestion it was filled for. */
  key: string;
  text: string;
}

/**
 * Pre-fills an empty composer with the open question's suggested answer, and offers *send*
 * to the question's card. Returns whether the composer still shows that pre-fill unedited.
 * *fill* must put text in the composer without saving it as a draft.
 */
export function useFactoryQuestionComposer({
  conversationId,
  open,
  text,
  canFill,
  canAnswer,
  fill,
  send,
}: {
  conversationId: string | null;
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
  const replyText = open?.replyText ?? null;
  const prefillKey = question === null || suggestion === null ? null : `${question}\n${suggestion}`;
  useEffect(() => {
    if (prefill !== null) {
      // Switching chats restores that chat's own draft in place of this one.
      if (prefill.conversationId !== conversationId) setPrefill(null);
      else if (text !== prefill.text) {
        declinedPrefills.set(prefill.conversationId, prefill.key);
        setPrefill(null);
      } else if (prefill.key !== prefillKey) {
        // Answered, or a newer reply moved on: the unedited suggestion was never the owner's.
        fill("");
        setPrefill(null);
      }
      return;
    }
    if (conversationId === null || prefillKey === null || suggestion === null) return;
    if (!canFill || declinedPrefills.get(conversationId) === prefillKey) return;
    // A composer that remounts over its unedited pre-fill (a side chat's tab) still shows it.
    if (text !== suggestion) {
      if (text.trim() !== "") return;
      fill(suggestion);
    }
    setPrefill({ conversationId, key: prefillKey, text: suggestion });
  }, [prefill, conversationId, prefillKey, suggestion, text, canFill, fill]);

  const sendRef = useRef(send);
  useEffect(() => {
    sendRef.current = send;
  });
  useEffect(() => {
    if (!canAnswer || conversationId === null || question === null || replyText === null) return;
    const offer: FactoryQuestionAnswer = {
      question,
      suggestion,
      replyText,
      send: (answer) => sendRef.current(answer),
    };
    useOfferedAnswers.setState((offers) => ({ ...offers, [conversationId]: offer }), true);
    return () =>
      useOfferedAnswers.setState((offers) => {
        if (offers[conversationId] !== offer) return offers;
        const { [conversationId]: _withdrawn, ...rest } = offers;
        return rest;
      }, true);
  }, [canAnswer, conversationId, question, suggestion, replyText]);

  return prefill?.conversationId === conversationId && prefill.text === text;
}

/** Forgets every offer and declined pre-fill; for tests. */
export function resetFactoryQuestionAnswers(): void {
  declinedPrefills.clear();
  useOfferedAnswers.setState({}, true);
}
