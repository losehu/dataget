#!/usr/bin/env python3
"""Make a timestamp-repaired copy; never overwrite an episode or its manifest."""
import argparse
import datetime
import json
import os
from pathlib import Path

import h5py
import numpy as np

from action_alignment import alignment_limits
from recorder import CameraPairer, inspect_quality
from storage import require_storage


def repair(source, output_dir):
    source, output_dir = Path(source), Path(output_dir)
    if '.partial.' in source.name or '.pending.' in source.name:
        raise ValueError('Only repair finalized files, never an active/pending recording')
    target = output_dir / (source.stem+'.realigned.hdf5')
    partial = target.with_suffix('.partial.hdf5')
    if target.exists() or partial.exists():
        raise FileExistsError('Refusing to overwrite an existing repaired copy: '+str(target))
    with h5py.File(source, 'r') as src:
        if 'archive_format' in src.attrs:
            raise ValueError('Frame re-pairing requires the original per-frame JPEG recording')
        cfg = json.loads(src.attrs['config_json'])
        require_storage(dict(cfg,data_root=str(output_dir)))
        output_dir.mkdir(parents=True, exist_ok=True)
        names = [c['name'] for c in cfg['cameras']]
        n = len(src['action'])
        if n<2 or 'realigned_from' in src.attrs:
            raise ValueError('Source must contain at least two rows and not already be a repaired copy')
        frames = {}
        row_by_number = {}
        for name in names:
            ts = src['timing/'+name+'/capture_monotonic'][:]
            ids = src['timing/'+name+'/frame_number'][:]
            clock_key='timing/'+name+'/clock_global'
            if clock_key in src and not src[clock_key][:].all():
                raise ValueError('Source contains invalid camera clock timestamps: '+name)
            if len(ts) != n or not np.isfinite(ts).all() or np.any(np.diff(ts)<=0) or np.any(np.diff(ids)<=0):
                raise ValueError('Non-monotonic/incomplete source camera data: '+name)
            frames[name] = [dict(t=float(t),number=int(k),clock_valid=True) for t,k in zip(ts,ids)]
            row_by_number[name] = {int(k):i for i,k in enumerate(ids)}
        pairer = CameraPairer(names,frames[names[0]][0]['t'],cfg['fps'],alignment_limits(cfg)[0]/1000)
        rows = [[] for name in names]
        while True:
            pair = pairer.take(frames)
            if pair is None:break
            for k in range(len(names)):rows[k].append(row_by_number[names[k]][pair[k]['number']])
        indices = [np.asarray(x,dtype=np.int64) for x in rows]
        if len(indices[0])<2:
            raise ValueError('Fewer than two matching image pairs; no repaired file created')
        with h5py.File(partial,'x') as out:
            for key,value in src.attrs.items():out.attrs[key]=value
            def copy_item(name,obj):
                if isinstance(obj,h5py.Group):
                    group=out.require_group(name)
                    for key,value in obj.attrs.items():group.attrs[key]=value
                    return
                if not name.startswith(('control/', 'local_can/')) and obj.shape and obj.shape[0]==n:
                    camera_index = next((index for index,camera in enumerate(names)
                        if name=='observations/images/'+camera or name.startswith('timing/'+camera+'/')), 0)
                    selected=indices[camera_index]
                    ds=out.create_dataset(name,data=obj[selected],dtype=obj.dtype,
                                          maxshape=(None,)+obj.shape[1:],chunks=obj.chunks or True)
                    for key,value in obj.attrs.items():ds.attrs[key]=value
                else:
                    src.copy(obj,out,name=name)
            src.visititems(copy_item)
            if src.attrs.get('local_can_version') and src.attrs.get('host_metadata_matched_frames') == n:
                out.attrs['host_metadata_matched_frames'] = len(indices[0])
            anchors = out['timing/'+names[0]+'/capture_monotonic'][:]
            out['timestamp'][:] = anchors - anchors[0]
            out.attrs['timestamp_source'] = 'anchor_monotonic_relative'
            for index,name in enumerate(names):
                out.create_dataset('repair/source_'+name+'_row',data=indices[index])
            if 'timing/write_monotonic' in src:
                writes=src['timing/write_monotonic'][:]
                for index,name in enumerate(names):
                    out.create_dataset('repair/source_'+name+'_write_monotonic',data=writes[indices[index]])
                out['timing/write_monotonic'][:]=np.max(np.stack([writes[selected] for selected in indices]),axis=0)
                out.attrs['write_time_semantics']='latest original commit of all selected image rows; not repair execution time'
            capture=[out['timing/'+name+'/capture_monotonic'][:] for name in names]
            out.attrs['measured_fps']=(len(indices[0])-1)/(capture[0][-1]-capture[0][0])
            out.attrs['max_camera_frame_skew_s']=float(np.max(np.ptp(np.stack(capture),axis=0)))
            out.attrs['camera_pairing_dropped_json']=json.dumps({name:n-len(indices[k]) for k,name in enumerate(names)})
            out.attrs['cam1_reused_frames']=0
            out.attrs['camera_pairing_version']='offline_timestamp_repair_v2'
            out.attrs['time_alignment']='offline bounded timestamp re-pair; cam0 state/action rows unchanged; original source timestamps and indices retained; missing images not synthesized'
            out.attrs['realigned_from']=str(source.resolve())
            out.attrs['realigned_at']=datetime.datetime.now().astimezone().isoformat()
            out.attrs['review_status']='pending'
            error=src.attrs.get('error') or None
        report=inspect_quality(partial,cfg,error=error)
        report['repair']={'source':str(source.resolve()),'original_frames':n,'paired_frames':len(indices[0]),
                          'unmatched_images_each_camera':n-len(indices[0]),'original_preserved':True,
                          'note':'Camera pairing repaired only; original missing frames/abort are not repaired.'}
        with h5py.File(partial,'r+') as out:
            out.attrs['quality_json']=json.dumps(report,ensure_ascii=False)
            out.attrs['retained_with_issues']=bool(report['issues'])
            out.flush()
            os.fsync(out.id.get_vfd_handle())
    partial.rename(target)
    target.with_suffix('.quality.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    return target,report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sources',type=Path,nargs='+')
    parser.add_argument('--output-dir',type=Path,required=True)
    args=parser.parse_args()
    for source in args.sources:
        target,report=repair(source,args.output_dir)
        print(json.dumps(dict(file=str(target),quality=report),ensure_ascii=False),flush=True)
