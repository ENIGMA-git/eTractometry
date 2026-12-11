include { RECONSTRUCT_GQI       } from '../modules/dsi_studio/model'
include { CROP_DWI              } from '../modules/crop_dwi'
include { IMPORT_EXTRA_MAPS     } from '../modules/extra_maps'
include { RENDER_MODEL_QC       } from '../modules/qc'
include { BUILD_DIFFUSION_HTML  } from '../modules/qc'

workflow DIFFUSION_MODELING {

    take:
    subject_inputs
    extra_maps
    metrics
    extra_map_names
    cortical_atlas_mni
    qa_template_1mm
    md_template_1mm
    output_dir
    subjects_list
    dataset

    main:
    
    // crop DWI files so that they are not resampled by registration
    routed_inputs = subject_inputs.branch { sample ->
        sz: sample[1]
        nii: true
    }

    // sample = [subject, is_sz, bval, bvec, b_table, has_b_table,
    //           dwi, mask, has_mask, resample_to]
    crop_tasks = routed_inputs.nii.map { inputs ->
        def gradient = inputs[5] ? inputs[4] : inputs[2]
        def mask = inputs[8] ? inputs[7] : gradient
        tuple(inputs, inputs[6], mask)
    }
   
    CROP_DWI(crop_tasks)

    cropped_inputs = CROP_DWI.out.cropped.map { meta, cropped_dwi, cropped_mask ->
        def updated = meta.toList()
        updated[6] = cropped_dwi
        updated[7] = cropped_mask
        updated
    }

    RECONSTRUCT_GQI(
        routed_inputs.sz.mix(cropped_inputs), 
        metrics,
        qa_template_1mm,
        md_template_1mm,
    )

    // Subject-space extra maps (e.g. NODDI) on the GQI grid; subjects missing one are profiled without it
    metric_maps = RECONSTRUCT_GQI.out.metric_maps
    if (extra_map_names) {
        IMPORT_EXTRA_MAPS(
            extra_maps.combine(RECONSTRUCT_GQI.out.metric_maps, by: 0)
        )
        metric_maps = metric_maps
            .join(IMPORT_EXTRA_MAPS.out.metric_maps, remainder: true)
            .map { subject, gqi_maps, imported -> tuple(subject, imported ? [gqi_maps, imported].flatten() : gqi_maps) }
    }

    model_qc_in = RECONSTRUCT_GQI.out.qa_mni
        .combine(metric_maps, by: 0)
    RENDER_MODEL_QC(
        model_qc_in, 
        cortical_atlas_mni
    )

    model_qc_pngs_all = RENDER_MODEL_QC.out.model_qc_pngs.collect()
    BUILD_DIFFUSION_HTML(
        model_qc_pngs_all, 
        output_dir, 
        ([metrics] + extra_map_names).join(','), 
        subjects_list, 
        dataset
    )

    emit:
    qc_dwi        = RECONSTRUCT_GQI.out.qc_dwi
    gqi_model     = RECONSTRUCT_GQI.out.gqi_model
    qc_model      = RECONSTRUCT_GQI.out.qc_model
    mapping_mz    = RECONSTRUCT_GQI.out.mapping_mz
    qa_mni        = RECONSTRUCT_GQI.out.qa_mni
    md_mni        = RECONSTRUCT_GQI.out.md_mni
    warp          = RECONSTRUCT_GQI.out.warp
    inverse_warp  = RECONSTRUCT_GQI.out.inverse_warp
    metric_maps   = metric_maps
    model_qc_pngs = RENDER_MODEL_QC.out.model_qc_pngs
}
