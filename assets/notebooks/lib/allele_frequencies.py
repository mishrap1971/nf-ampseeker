import gzip
import os
import re
import urllib.parse

import numpy as np
import pandas as pd
import plotly.express as px

import warnings
warnings.filterwarnings('ignore')

import shared as amp

def vcf_to_snp_dataframe(vcf_path, metadata, platform, filter_missing=None):
    """Build a SNP-level dataframe from a VCF.

    Parameters
    ----------
    vcf_path : str or path-like
        Path to the VCF file.
    metadata : pandas.DataFrame
        Sample metadata used to align and filter the genotype array.
    platform : {"illumina", "nanopore"}
        Sequencing platform passed through to variant loading.
    filter_missing : float, optional
        Maximum allowed fraction of missing calls per site.

    Returns
    -------
    tuple
        Tuple of `(snp_df, geno)` where `snp_df` is exploded to one row per
        alternate allele and `geno` is the filtered genotype array.
    """
    geno, pos, contig, metadata, ref, alt, ann = amp.load_variants(
        vcf_path=vcf_path,
        metadata=metadata,
        platform=platform,
        filter_missing=filter_missing,
        filter_indel=True,
    )
    
    # make dataframe of variant positions and merge with bed
    snp_df = pd.DataFrame({'contig':contig, 'pos':pos, 'ref':ref, 'alt':[list(a[a != ""]) for a in alt], 'ann':ann})

    snp_df = snp_df.explode('alt').reset_index().rename(columns={'index':'variant_index'})
    snp_df = snp_df.assign(alt_index=snp_df.groupby(['contig','pos']).cumcount() + 1) 
    snp_df = snp_df.assign(label=lambda x: x.pos.astype(str) + " | " +  x.alt.fillna('NA'))
    snp_df.head(2)

    # split and find correct annotation 
    df = snp_df.assign(ann=lambda x: x.ann.str.split(","))
    anns = []
    for i, row in df.iterrows():
        alt = row['alt']
        row_ann = row["ann"]
        if not isinstance(row_ann, list):
            ann = ""
        else:
            # keep only RD Vgsc annotations
            if 'AGAP004707' in ','.join(row_ann):
                row_ann = [a for a in row_ann if "AGAP004707-RD" in a]

            ann = ",".join([a for a in row_ann if isinstance(a, str) and isinstance(alt, str) and a.startswith(alt)])
        anns.append(ann)

    snp_df = snp_df.assign(ann=anns)
    
    return snp_df, geno

def gene_names_from_gff(gff_path, max_len=40):
    """Map gene IDs to gene names from a GFF3 file.

    Uses the gene's ``Name`` attribute when it has one. Otherwise (e.g.
    VEuPathDB GFFs without names) uses a shortened ``description``: URL
    escapes decoded, ``[Source:...]`` and ``, transcript variant ...`` removed.

    Parameters
    ----------
    gff_path : str or None
        Path to a GFF3 file (optionally gzipped). Empty or missing gives {}.
    max_len : int, default=40
        Names longer than this are shortened, so plot labels stay readable.

    Returns
    -------
    dict
        Gene ID -> gene name.
    """
    names = {}
    if not gff_path or not os.path.exists(gff_path):
        return names

    opener = gzip.open if str(gff_path).endswith(".gz") else open
    with opener(gff_path, "rt") as f:
        for line in f:
            if line.startswith("#"):
                continue
            cols = line.rstrip("\n").split("\t")
            if len(cols) < 9 or not cols[2].endswith("gene"):
                continue
            attrs = dict(kv.split("=", 1) for kv in cols[8].split(";") if "=" in kv)
            gene_id = attrs.get("ID")
            if not gene_id:
                continue
            name = attrs.get("Name") or attrs.get("description", "")
            name = urllib.parse.unquote(name)
            name = re.sub(r"\s*\[Source:.*?\]", "", name)
            name = re.split(r",\s*transcript variant", name)[0]
            name = name.split(" | ")[0].strip()
            if len(name) > max_len:
                name = name[: max_len - 3].rstrip() + "..."
            if name:
                names[gene_id] = name
                # Ensembl-style IDs ("gene:AGAP004707") are reported without the prefix by snpEff
                if gene_id.startswith("gene:"):
                    names[gene_id[len("gene:"):]] = name
    return names


def calculate_frequencies_cohort(snp_df, metadata, geno, cohort_col, af_filter, missense_filter, gene_names=None):
    """Calculate cohort-specific alternate allele frequencies.

    Parameters
    ----------
    snp_df : pandas.DataFrame
        SNP dataframe produced by :func:`vcf_to_snp_dataframe`.
    metadata : pandas.DataFrame
        Sample metadata aligned to `geno`.
    geno : allel.GenotypeArray
        Genotype array used to derive allele counts.
    cohort_col : str
        Metadata column defining cohorts.
    af_filter : bool
        Whether to retain only variants with frequency above 0.05 in at least
        one cohort.
    missense_filter : bool
        Whether to retain only missense variants.
    gene_names : dict, optional
        Gene ID -> gene name, from :func:`gene_names_from_gff`. Used for the
        ``gene_name`` column and the row labels; when a gene ID is not in it,
        snpEff's gene name is used.

    Returns
    -------
    pandas.DataFrame
        SNP annotation and frequency table indexed by formatted variant label.
    """
    np.seterr(all="ignore")
    
    df = snp_df.copy()
    
    # get indices of each cohort
    coh_dict = {}
    cohs = metadata[cohort_col].unique()
    cohs = cohs[~pd.isnull(cohs)]
    for coh in cohs:
        coh_dict[coh] = np.where(metadata[cohort_col] == coh)[0]
    
    # get allele counts for each population
    ac = geno.count_alleles_subpops(coh_dict, max_allele=3)
    
    for coh in cohs:
        total_counts = []
        alt_counts = []
        for i, row in df.iterrows():
            var_idx = row['variant_index']
            alt_idx = row['alt_index']
            total_counts.append(ac[coh][var_idx,:].sum())
            alt_counts.append(ac[coh][var_idx, alt_idx])

        df.loc[:, f'count_{coh}'] = np.array(alt_counts)
        df.loc[:, f'frq_{coh}'] = np.round(np.array(alt_counts)/np.array(total_counts), 3)
    
    freq_df = df.set_index('label').filter(like='frq')
    
    ann_df = snp_df.ann.str.split("|", expand=True).iloc[:, :11].drop(columns=[0,7,8])
    ann_df.columns = ['type', 'effect', 'gene', 'geneID', 'modifier', 'transcript', 'base_change', 'aa_change']
    snp_df = pd.concat([snp_df[['contig', 'pos', 'ref', 'alt']], ann_df], axis=1)
    snp_freq_df = pd.concat([snp_df, freq_df.reset_index()], axis=1)

    # gene name from the GFF if given, else snpEff's gene name (which is the gene ID when the GFF has no Name)
    gene_names = gene_names or {}
    gene_id = snp_freq_df.geneID.fillna("")
    gene_name = gene_id.map(gene_names).fillna(snp_freq_df.gene).fillna("")
    snp_freq_df.insert(snp_freq_df.columns.get_loc("geneID") + 1, "gene_name", gene_name)
    gene_label = np.where((gene_name != "") & (gene_name != gene_id), gene_name + " (" + gene_id + ")", gene_id)

    snp_freq_df = snp_freq_df.assign(label=
                  lambda x: x.contig + " | " + gene_label + " | " + x.pos.astype(str) + " | " + x.aa_change.str.replace("p.", "") + " | " + x.alt.fillna(" ")
                 )
    
    if af_filter:
        af_pass = (snp_freq_df.filter(like='frq') > 0.05).any(axis=1)
        snp_freq_df = snp_freq_df[af_pass]
    
    if missense_filter:
        snp_freq_df = snp_freq_df.query("type == 'missense_variant'")
    
    return snp_freq_df.set_index('label')

def plot_allele_frequencies(df, cohort_col, colscale="Reds"):
    """Plot a heatmap of alternate allele frequencies.

    Parameters
    ----------
    df : pandas.DataFrame
        Matrix-like dataframe of allele frequencies.
    cohort_col : str
        Cohort label used in the plot title.
    colscale : str, default="Reds"
        Plotly continuous color scale name.

    Returns
    -------
    plotly.graph_objects.Figure
        Heatmap figure of allele frequencies by cohort.
    """
    fig = px.imshow(
            img=df,
            zmin=0,
            zmax=1,
            width=np.max([800, df.shape[1] * 100]),
            height=200 + (df.shape[0] * 18),
            text_auto=True,
            aspect=1,
            color_continuous_scale=colscale,
            title=f"Allele frequencies | by {cohort_col}",
        template='simple_white'
        )
    fig.update(layout_coloraxis_showscale=False)

    return fig
