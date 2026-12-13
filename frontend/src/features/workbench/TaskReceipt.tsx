import { section, toTaskId } from '../contracts.ts';
import type { FeatureContext } from '../contracts.ts';

export function TaskReceipt({ context, id, message, open, source }: {
  context: FeatureContext; id: unknown; message: string; open?(id: string): void; source?: string;
}) {
  const taskId = typeof id === 'string' ? toTaskId(id) : undefined;
  return <div className="pc-tools task-receipt">
    <span role="status">{message}{source && <span className="pc-wrap muted"> 原任务 {source}</span>}</span>
    {taskId && <button type="button" className="btn" onClick={() => {
      if (open) open(taskId);
      else context.navigate(section('workbench', { task_id: taskId }));
    }}>查看任务详情</button>}
  </div>;
}
