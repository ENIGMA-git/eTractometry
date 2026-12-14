def requiredBuanCsv(output_dir, subject, bundle, metric_maps) {
    def paths = [metric_maps].flatten().collect { m -> "BUAN/${bundle}/${subject}_${bundle}_${m.name - (subject + '.odf.gqi.fz.') - '.nii.gz'}.csv" }
    return paths.find { p -> !file("${output_dir}/subjects/${subject}/${p}").exists() } ?: paths[0]
}

process BUAN_TRACTOMETRY {

    label 'medium'
    label 'python_tools'

    tag "${subject}_${bundle}"
    
    storeDir "${params.output_dir}/subjects/${subject}"

    input:
    tuple val(subject), val(bundle), path(org_bundle), path(warp), path(qa_mni), val(extrapolate), path(metric_maps), path(ref_bundle), val(cam_views)

    output:
    tuple val(subject), val(bundle), path("BUAN/${bundle}/${subject}_${bundle}_*.csv"), emit: buan_profiles
    path "${requiredBuanCsv(params.output_dir, subject, bundle, metric_maps)}"
    tuple val(subject), val(bundle),
        path("qc_images/buan/${bundle}/tract_${subject}_${bundle}_${cam_views[0]}.png"),
        path("qc_images/buan/${bundle}/tract_${subject}_${bundle}_${cam_views[1]}.png"),
        path("qc_images/buan/${bundle}/tract_${subject}_${bundle}_${cam_views[2]}.png"),
        path("qc_images/buan/${bundle}/tract_${subject}_${bundle}_${cam_views[3]}.png"), emit: buan_qc_pngs

    script:
    def csv_outputs = [metric_maps].flatten().collect { m -> "\"${subject}_${bundle}_${m.name - (subject + '.odf.gqi.fz.') - '.nii.gz'}.csv\"" }.join(' ')
    def qc_pngs     = cam_views.collect { v -> "\"tract_${subject}_${bundle}_${v}.png\"" }.join(' ')
    """
    # Along tract profiles
    buan_profile.py \\
        --subject ${subject} \\
        --bundle ${bundle} \\
        --org_bundle "${org_bundle}" \\
        --ref_bundle "${ref_bundle}" \\
        --warp "${warp}" \\
        --warp_source "dsi_studio" \\
        --warp_ref "${qa_mni}" \\
        --scalar_maps ${metric_maps} \\
        --s_len 5.0 \\
        --robust_method "${extrapolate}" \\
        --outputs ${csv_outputs}

    dive --glass_brain --background 1 --mode cli --zoom 1.5 \\
        --tract_width 3 --tract "${org_bundle}" \\
        --warp "${warp}" \\
        --cam_view ${cam_views.join(' ')} \\
        --warp_source dsi_studio \\
        --warp_ref "${qa_mni}" \\
        --seg_method "${extrapolate}" \\
        --s_len 5.0 \\
        --output tract_${subject}_${bundle}

    # outputs out into storeDir subdirs
    mkdir -p BUAN/${bundle} qc_images/buan/${bundle}
    mv ${csv_outputs} BUAN/${bundle}/
    mv ${qc_pngs} qc_images/buan/${bundle}/
    """
}
