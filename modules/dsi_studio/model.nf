process RECONSTRUCT_GQI {

    label 'medium'
    label 'dsi_studio'

    tag "${subject}"
    
    storeDir "${params.output_dir}/subjects/${subject}"

    input:
    // tuple val(subject), val(is_sz), path(bval), path(bvec), path(b_table), val(has_b_table), path(dwi), path(mask), val(has_mask), val(resample_to)
    tuple val(subject), val(is_sz), path(bval, stageAs: 'aux.bval'), path(bvec, stageAs: 'aux.bvec'), path(b_table, stageAs: 'aux.b_table.txt'), val(has_b_table), path(dwi), path(mask, stageAs: 'aux.mask'), val(has_mask), val(resample_to)
    val metrics
    path qa_template_1mm
    path qa_template_2mm
    path rd_template_1mm
    path rd_template_2mm

    output:
    tuple val(subject), path("model/${subject}.sz.txt"),                                                  emit: qc_dwi
    tuple val(subject), path("model/${subject}.odf.gqi.fz"),                                              emit: gqi_model
    tuple val(subject), path("model/${subject}.full.odf.gqi.fz"),                                         emit: full_gqi_model
    tuple val(subject), path("model/${subject}.crop.json"),                                               emit: crop_geometry
    tuple val(subject), path("model/${subject}.odf.gqi.fz.txt"),                                          emit: qc_model
    tuple val(subject), path("model/${subject}.odf.gqi.fz.human.mz"),                                     emit: mapping_mz
    tuple val(subject), path("maps/${subject}.qa.mni.nii.gz"),                                            emit: qa_mni
    tuple val(subject), path("maps/${subject}.rd.mni.nii.gz"),                                            emit: rd_mni
    tuple val(subject), path("model/${subject}.1Warp.nii.gz"),                                            emit: warp
    tuple val(subject), path("model/${subject}.1InverseWarp.nii.gz"),                                     emit: inverse_warp
    tuple val(subject), path("maps/${subject}.odf.gqi.fz.*.nii.gz"),                                      emit: metric_maps
    path "model/${subject}.done",                                                                         emit: done

    script:
    def sz_name = "${subject}.sz"
    def gradient_args = has_b_table ? "--b_table=\"${b_table}\"" : "--bval=\"${bval}\" --bvec=\"${bvec}\""
    def src_step = is_sz
        ? "[ \"${dwi}\" = \"${sz_name}\" ] || ln -sf \"${dwi}\" \"${sz_name}\""
        : """dsi_studio --action=src \\
        --thread_count=${task.cpus} \\
        --source=\"${dwi}\" \\
        ${gradient_args} \\
        --output=\"${sz_name}\""""
    
    // Brain mask is optional with .sz
    def mask_arg     = has_mask ? "--mask=\"${mask}\"" : ''
    def make_iso_arg = resample_to.toString() == '0' ? '' : "--make_isotropic=${resample_to}"
    """
    export HOME="\${PWD}/.home"
    export XDG_DATA_HOME="\${PWD}/.xdg_data"
    export XDG_CACHE_HOME="\${PWD}/.xdg_cache"
    export XDG_CONFIG_HOME="\${PWD}/.xdg_config"
    mkdir -p "\${HOME}" "\${XDG_DATA_HOME}" "\${XDG_CACHE_HOME}" "\${XDG_CONFIG_HOME}"
    export LANG=C.UTF-8
    export LC_ALL=C.UTF-8
    echo "HOME=\${HOME}"
    echo "XDG_DATA_HOME=\${XDG_DATA_HOME}"

    # source: build .sz from NIfTI when needed, else reuse the existing .sz
    ${src_step}

    # QC source
    dsi_studio --action=qc \\
        --thread_count=${task.cpus} \\
        --source="${subject}.sz" \\
        --check_btable=1 \\
        --output="${subject}.sz.txt"

    # Make GQI model
    dsi_studio --action=rec \\
        --thread_count=${task.cpus} \\
        --source="${subject}.sz" \\
        ${mask_arg} \\
        --method=4 --param=1.25 --other_output=all \\
        ${make_iso_arg} \\
        --output="${subject}.odf.gqi.fz"

    # QC GQI
    dsi_studio --action=qc \\
        --thread_count=${task.cpus} \\
        --source="${subject}.odf.gqi.fz" \\
        --output="${subject}.odf.gqi.fz.txt"

    # Read the reconstructed models resolution, rounding to the nearest available atlas.
    atlas_res=\$(awk -F'\t' '
        NR == 1 {
            for (i = 1; i <= NF; i++)
                if (tolower(\$i) == "resolution") col = i
            next
        }
        NR == 2 && col {
            split(\$col, vs, " ")
            if (vs[1] ~ /^[0-9]*[.]?[0-9]+([eE][+-]?[0-9]+)?\$/ && vs[1] + 0 > 0) {
                print (vs[1] + 0 < 1.5 ? 1 : 2)
                valid = 1
            }
        }
        END { if (!valid) exit 1 }
    ' "${subject}.odf.gqi.fz.txt") || {
        echo "Error: missing or invalid reconstructed resolution in ${subject}.odf.gqi.fz.txt" >&2
        exit 1
    }
    case "\${atlas_res}" in
        1) qa_ref="${qa_template_1mm}"; rd_ref="${rd_template_1mm}" ;;
        2) qa_ref="${qa_template_2mm}"; rd_ref="${rd_template_2mm}" ;;
    esac
    echo "Selected \${atlas_res} mm QA/RD atlases from ${subject}.odf.gqi.fz.txt"

    # Export native QA/RD for registration, independently of the requested metric maps.
    dsi_studio --action=exp \\
        --thread_count=${task.cpus} \\
        --source="${subject}.odf.gqi.fz" \\
        --export=qa,rd
    mv "${subject}.odf.gqi.fz.qa.nii.gz" "${subject}.qa.nii.gz"
    mv "${subject}.odf.gqi.fz.rd.nii.gz" "${subject}.rd.nii.gz"

    # Register QA and RD together, retaining the mapping name consumed by AutoTrack.
    dsi_studio --action=reg \\
        --thread_count=${task.cpus} \\
        --source="${subject}.qa.nii.gz,${subject}.rd.nii.gz" \\
        --to="\${qa_ref},\${rd_ref}" \\
        --output_mapping="${subject}.odf.gqi.fz.human.mz" \\
        --resolution=1 --smoothing=0.1
    mv "${subject}.qa.nii.gz.wp.nii.gz" "${subject}.qa.mni.nii.gz"
    mv "${subject}.rd.nii.gz.wp.nii.gz" "${subject}.rd.mni.nii.gz"

    # Keep the full reconstruction; DSI Studio crops a copy onto the .mz source grid.
    # Python only reads geometry, validates an integer crop, and checks the result.
    mkdir -p model
    mv "${subject}.odf.gqi.fz" "model/${subject}.full.odf.gqi.fz"
    mv "${subject}.odf.gqi.fz.txt" "${subject}.full.odf.gqi.fz.txt"
    crop_dsi_model.py \\
        --model "model/${subject}.full.odf.gqi.fz" \\
        --mapping "${subject}.odf.gqi.fz.human.mz" \\
        --output "${subject}.odf.gqi.fz" \\
        --report "model/${subject}.crop.json" \\
        --thread-count=${task.cpus}

    # AutoTrack rejects a mapping older than its model. Keep the registration bytes
    # unchanged, but refresh its timestamp after creating the cropped model.
    touch "${subject}.odf.gqi.fz.human.mz"

    # The published QC report and all requested native metrics describe the cropped grid.
    dsi_studio --action=qc \\
        --thread_count=${task.cpus} \\
        --source="${subject}.odf.gqi.fz" \\
        --output="${subject}.odf.gqi.fz.txt"

    # Export forward/inverse coordinate fields from the same multimodal mapping.
    dsi_studio --action=reg \\
        --thread_count=${task.cpus} \\
        --to="\${qa_ref},\${rd_ref}" \\
        --mapping="${subject}.odf.gqi.fz.human.mz" \\
        --output_mapping="${subject}.transform.nii.gz"
    mv "${subject}.transform.nii.gz"     "${subject}.1Warp.nii.gz"
    mv "${subject}.transform.inv.nii.gz" "${subject}.1InverseWarp.nii.gz"

    IFS=',' read -ra REQ_METRICS <<< "${metrics}"
    for m in "\${REQ_METRICS[@]}"; do
        dsi_studio --action=exp \\
            --thread_count=${task.cpus} \\
            --source="${subject}.odf.gqi.fz" \\
            --export="\${m}" \\
        || echo "Warning: metric '\${m}' unavailable for ${subject}; skipping" >&2
    done

    # Outputs out into storeDir subdirs
    mkdir -p model maps
    mv ${subject}.sz.txt \\
        ${subject}.odf.gqi.fz \\
        ${subject}.odf.gqi.fz.txt \\
        ${subject}.odf.gqi.fz.human.mz \\
        ${subject}.1Warp.nii.gz \\
        ${subject}.1InverseWarp.nii.gz \\
        model/
    mv ${subject}.qa.mni.nii.gz ${subject}.rd.mni.nii.gz maps/
    mv ${subject}.odf.gqi.fz.*.nii.gz maps/

    # completion marker:
    if [ -s "model/${subject}.odf.gqi.fz" ] && \\
       [ -s "model/${subject}.full.odf.gqi.fz" ] && \\
       [ -s "model/${subject}.crop.json" ] && \\
       [ -s "model/${subject}.odf.gqi.fz.human.mz" ] && \\
       [ -s "model/${subject}.1Warp.nii.gz" ] && \\
       [ -s "model/${subject}.1InverseWarp.nii.gz" ] && \\
       [ -s "maps/${subject}.qa.mni.nii.gz" ] && \\
       [ -s "maps/${subject}.rd.mni.nii.gz" ]; then
        touch model/${subject}.done
    else
        echo "Error: RECONSTRUCT_GQI incomplete for ${subject}" >&2
        exit 1
    fi
    """
}
