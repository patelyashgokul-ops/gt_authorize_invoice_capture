def migrate(cr, version):
    # The first response can be inconclusive. Only use a protected success event.
    cr.execute("""
        UPDATE gt_authorize_operation o SET captured_at = evidence.stamp
        FROM (
            SELECT operation_id, MIN(event_at) AS stamp
            FROM gt_authorize_audit_event
            WHERE event = 'confirmed' AND new_state = 'succeeded'
            GROUP BY operation_id
        ) evidence
        WHERE o.id = evidence.operation_id AND o.captured_at IS NULL
          AND o.kind IN ('capture', 'authorize_capture')
    """)
