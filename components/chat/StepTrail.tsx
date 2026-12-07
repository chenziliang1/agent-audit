"use client"

import type { AgentStep } from "@/lib/agent/contract"
import type { SiteConfig } from "@/lib/site/schema"
import { cn } from "@/lib/utils"

type StepLabels = SiteConfig["chat"]["steps"]

/**
 * What the agent did to reach an answer, one line per tool call: the working
 * paper behind a verdict.
 *
 * While the agent works the lines appear as its calls start, the newest one
 * marked as in progress. Once the answer is there the trail folds into one
 * line with the number of steps, so the verdict stays the first thing read
 * and the work behind it is one click away.
 *
 * A step names a tool and, when the call is about one, a session or an agent.
 * It never shows a call's result: that is the answer's job.
 */
export function StepTrail({
  steps,
  active,
  labels,
}: {
  steps: AgentStep[]
  /** The agent is still working: the last step has not finished. */
  active: boolean
  labels: StepLabels
}) {
  const lines = (
    <ol className="flex flex-col gap-1.5">
      {steps.map((step, index) => {
        const running = active && index === steps.length - 1
        return (
          <li key={index} className="flex min-w-0 items-baseline gap-2.5 font-mono text-xs">
            <span aria-hidden="true" className="flex w-3 shrink-0 justify-center text-slate-500">
              {running ? (
                <span className="inline-block h-1.5 w-1.5 -translate-y-px rounded-full bg-brand animate-pulse motion-reduce:animate-none" />
              ) : (
                "\u2713"
              )}
            </span>
            <span className={cn("shrink-0", running ? "text-primary" : "text-slate-600")}>
              {labels.tools[step.tool] ?? labels.otherTool}
            </span>
            {step.target && <span className="min-w-0 truncate text-slate-500">{step.target}</span>}
          </li>
        )
      })}
    </ol>
  )

  if (active) {
    return (
      <div role="status" aria-live="polite" className="flex flex-col gap-2">
        <span className="font-mono text-xs uppercase tracking-wider text-slate-600">
          {labels.workingLabel}
        </span>
        {lines}
      </div>
    )
  }

  return (
    <details className="group">
      <summary className="flex cursor-pointer list-none items-center gap-2 font-mono text-xs uppercase tracking-wider text-slate-500 transition-colors hover:text-primary focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand [&::-webkit-details-marker]:hidden">
        <svg
          aria-hidden="true"
          className="h-3 w-3 transition-transform group-open:rotate-90"
          fill="none"
          viewBox="0 0 24 24"
          stroke="currentColor"
        >
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" />
        </svg>
        <span>
          {labels.doneLabel} · {steps.length}
        </span>
      </summary>
      <div className="mt-2.5 border-l border-slate-300 pl-3">{lines}</div>
    </details>
  )
}
