window.HistoryView = {
  props: ["events"],
  template: `
  <div class="panel">
    <h3>业务时间线</h3>
    <table>
      <thead><tr><th>类型</th><th>编码</th><th>状态</th><th>申请人</th><th>审批人</th><th>时间</th></tr></thead>
      <tbody>
        <tr v-for="(r,i) in events" :key="i">
          <td>{{ r.kind }}</td><td>{{ r.code }}</td>
          <td>
            <span class="tag" :class="r.kind==='risk_request' && r.status==='approved' ? 'ok' : (r.status==='rejected' ? 'danger' : '')">{{ r.status }}</span>
          </td>
          <td>{{ r.requested_by || '—' }}</td>
          <td>{{ r.approved_by || '—' }}</td>
          <td>{{ r.created_at }}</td>
        </tr>
      </tbody>
    </table>
    <p class="meta" style="margin-top:8px">
      风控解冻仅收录正式已决事件（双人签核齐备）；自批影子草案不进时间线，避免把未解冻呈现成已解冻。
    </p>
  </div>`
};
