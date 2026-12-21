"""Isolated path planning and rendering. No CAN or controller handles."""
import json
import os
from pathlib import Path
import pickle
import sys
import time
import numpy as np


def compute(hc, start, grip, target):
    logs = Path(__file__).resolve().parent / 'logs'
    start, target = np.asarray(start), np.asarray(target)
    result = {}
    if hc['planner'] == 'standby':   # any pose -> standby (needs robot_model/, kept out of the repo)
        from standby_planner import HomePlanner, dialog_prims, render_png, MODEL_DIR
        if not (MODEL_DIR / 'delivery_robot.urdf').exists():
            raise RuntimeError('缺少模型 %s（公司 URDF 不放仓库，见 README_智能回零.txt）' % MODEL_DIR)
    else:
        from home_planner import HomePlanner, dialog_prims, render_png
    planner = HomePlanner(margin=hc['margin_m'], ground_margin=hc['ground_margin_m'],
                          vmax_deg_s=hc['joint_speed_deg_s'], amax_deg_s2=hc['joint_accel_deg_s2'],
                          guard_height=hc['guard_height_m'])
    plan = planner.plan(start, target, gripper=grip)
    result['prims'] = dialog_prims(planner.model, plan)
    stamp = time.strftime('%Y%m%d_%H%M%S')
    (logs / 'home_plans').mkdir(parents=True, exist_ok=True)
    png = logs / 'home_plans' / ('plan_%s.png' % stamp)
    render_png(planner.model, plan, png, title='%s · %.1f s · %s°/s' % (
        plan.method, plan.duration, hc['joint_speed_deg_s']))
    result.update(plan=plan, png=str(png), stamp=stamp)
    return result


if __name__ == '__main__':
    # Keep stdout available for planner diagnostics, separate from the private result file.
    with os.fdopen(int(sys.argv[1]), 'wb') as output:
        try:
            os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
            result = compute(*json.loads(sys.argv[2]))
        except Exception as exc:
            result = dict(error=str(exc))
        pickle.dump(result, output, protocol=5)
